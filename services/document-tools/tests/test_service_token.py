"""The per-run bearer token of the document-tools service (#120).

run-all hands POLDER_DOCUMENT_TOOLS_TOKEN to this service and the gateway only. Every route
except ``GET /healthz`` needs ``Authorization: Bearer <token>``: without it any local process
could upload files, read job results, or read the API schema. A refusal is the same 401 whatever
was wrong, the body of a refused upload is never read, and the token is never logged.
"""

from __future__ import annotations

import hmac
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import polder_document_tools.app as tools_app
from polder_document_tools import auth
from polder_document_tools import queue as queue_mod

JOB_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
WRONG_TOKEN = "wrong-but-well-formed-token"
REFUSAL = b'{"detail":"unauthorized"}'


def _request(client: TestClient, route: str, headers: dict[str, str], pdf: bytes) -> Any:
    if route == "POST /extract":
        return client.post(
            "/extract",
            files={"file": ("doc.pdf", pdf, "application/pdf")},
            data={"tool_id": "pdf-origin"},
            headers=headers,
        )
    method, path = route.split(" ")
    return client.request(method, path, headers=headers)


PROTECTED = [
    "GET /tools",
    "POST /extract",
    f"GET /jobs/{JOB_ID}",
    "GET /openapi.json",
    "GET /docs",
    "GET /no-such-route",
]


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(tools_app.app) as test_client:
        yield test_client


def _assert_refused(response: Any) -> None:
    assert response.status_code == 401
    assert response.content == REFUSAL
    assert response.headers["www-authenticate"] == "Bearer"


# --- refused -------------------------------------------------------------------------------


@pytest.mark.parametrize("route", PROTECTED)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Bearer {WRONG_TOKEN}"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "test-only-document-tools-token"},
    ],
    ids=["none", "wrong", "basic", "scheme-only", "empty", "no-scheme"],
)
def test_a_request_without_the_right_token_is_refused(
    client: TestClient, make_pdf, route: str, headers: dict[str, str]
) -> None:
    _assert_refused(_request(client, route, headers, make_pdf(["x"])))


@pytest.mark.parametrize("route", PROTECTED)
def test_without_a_configured_token_every_protected_route_is_refused(
    monkeypatch: pytest.MonkeyPatch, make_pdf, service_token: str, route: str
) -> None:
    monkeypatch.delenv(auth.ENV_TOKEN)
    with TestClient(tools_app.app) as client:
        response = _request(
            client, route, {"Authorization": f"Bearer {service_token}"}, make_pdf(["x"])
        )
    _assert_refused(response)


@pytest.mark.parametrize("value", ["too-short", "white space in the token", "t" * 513])
def test_an_invalid_configured_token_counts_as_none(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(auth.ENV_TOKEN, value)
    with TestClient(tools_app.app) as client:
        response = client.get("/tools", headers={"Authorization": f"Bearer {value}"})
    _assert_refused(response)


def test_two_authorization_headers_are_refused(client: TestClient, service_token: str) -> None:
    header = ("Authorization", f"Bearer {service_token}")
    _assert_refused(client.get("/tools", headers=[header, header]))  # type: ignore[arg-type]


def test_a_websocket_without_the_token_is_closed(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect("/ws"):
        pass
    assert closed.value.code == 1008


def test_a_refused_upload_never_reaches_the_disk(
    client: TestClient, make_pdf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_ids: list[str] = []
    original = queue_mod.new_job_id
    monkeypatch.setattr(queue_mod, "new_job_id", lambda: job_ids.append("") or original())
    upload_dir = tmp_path / "uploads"
    assert upload_dir.is_dir()

    _assert_refused(_request(client, "POST /extract", {}, make_pdf(["secret line"])))

    assert job_ids == [], "the upload handler never ran"
    assert list(upload_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_the_middleware_never_reads_a_refused_body() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        pytest.fail("a refused request must not reach the app")

    async def receive() -> dict[str, Any]:
        pytest.fail("a refused request body must not be read")

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    middleware = auth.BearerTokenMiddleware(app, token=lambda: "test-only-document-tools-token")
    scope = {"type": "http", "method": "POST", "path": "/extract", "headers": []}
    await middleware(scope, receive, send)

    assert sent[0]["status"] == 401
    assert sent[1]["body"] == REFUSAL


# --- allowed -------------------------------------------------------------------------------


def test_healthz_answers_without_a_token(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("path", ["/healthz/", "//healthz", "/healthzx", "/healthz%2F", "/HEALTHZ"])
def test_only_the_exact_healthz_path_is_exempt(client: TestClient, path: str) -> None:
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 401
    assert response.content == REFUSAL


def test_healthz_answers_without_a_configured_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(auth.ENV_TOKEN)
    with TestClient(tools_app.app) as client:
        assert client.get("/healthz").status_code == 200


def test_the_right_token_reaches_every_route(
    client: TestClient, make_pdf, service_token: str
) -> None:
    headers = {"Authorization": f"Bearer {service_token}"}

    assert client.get("/tools", headers=headers).status_code == 200
    assert client.get("/openapi.json", headers=headers).status_code == 200
    assert client.get(f"/jobs/{JOB_ID}", headers=headers).status_code == 404  # unknown job
    extracted = _request(client, "POST /extract", headers, make_pdf(["x"]))
    assert extracted.status_code == 200
    job = client.get(f"/jobs/{extracted.json()['jobId']}", headers=headers)
    assert job.status_code == 200


def test_the_scheme_is_case_insensitive(client: TestClient, service_token: str) -> None:
    assert client.get("/tools", headers={"Authorization": f"bearer {service_token}"}).is_success


def test_the_token_is_compared_in_constant_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, service_token: str
) -> None:
    calls: list[tuple[Any, Any]] = []
    original = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return original(a, b)

    # The middleware lives in polder_sdk.bearer and looks compare_digest up on the hmac module.
    monkeypatch.setattr(hmac, "compare_digest", spy)

    assert client.get("/tools", headers={"Authorization": f"Bearer {service_token}"}).is_success
    _assert_refused(client.get("/tools", headers={"Authorization": f"Bearer {WRONG_TOKEN}"}))

    assert calls == [
        (service_token.encode(), service_token.encode()),
        (WRONG_TOKEN.encode(), service_token.encode()),
    ]


def test_the_token_is_read_at_startup_and_dropped_at_shutdown(service_token: str) -> None:
    with TestClient(tools_app.app):
        assert tools_app.state.token == service_token
    assert tools_app.state.token is None


def test_a_child_process_started_after_startup_does_not_see_the_token(
    service_token: str,
) -> None:
    with TestClient(tools_app.app):
        assert tools_app.state.token == service_token
        assert auth.ENV_TOKEN not in os.environ
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os,sys; sys.exit(int('POLDER_DOCUMENT_TOOLS_TOKEN' in os.environ))",
            ],
            check=False,
        )
    assert child.returncode == 0


# --- never logged --------------------------------------------------------------------------


def test_the_token_never_reaches_the_log(
    caplog: pytest.LogCaptureFixture, make_pdf, service_token: str
) -> None:
    caplog.set_level(logging.DEBUG)
    with TestClient(tools_app.app) as client:
        good = {"Authorization": f"Bearer {service_token}"}
        assert client.get("/tools", headers=good).is_success
        assert _request(client, "POST /extract", good, make_pdf(["x"])).is_success
        _assert_refused(client.get("/tools", headers={"Authorization": f"Bearer {WRONG_TOKEN}"}))
        _assert_refused(client.get("/tools"))

    assert caplog.records, "the service did log (startup, the queued job)"
    for record in caplog.records:
        text = f"{record.getMessage()} {record.__dict__!r}"
        assert service_token not in text
        assert WRONG_TOKEN not in text


@pytest.mark.parametrize("value", [None, "not a valid token!"])
def test_a_missing_or_invalid_token_gives_one_warning_without_the_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(auth.ENV_TOKEN)
    else:
        monkeypatch.setenv(auth.ENV_TOKEN, value)
    caplog.set_level(logging.DEBUG)

    with TestClient(tools_app.app) as client:
        _assert_refused(client.get("/tools"))
        _assert_refused(client.get("/tools"))

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert auth.ENV_TOKEN in warnings[0].getMessage()
    if value is not None:
        assert value not in caplog.text


def test_the_middleware_repr_does_not_show_the_token(service_token: str) -> None:
    middleware = auth.BearerTokenMiddleware(tools_app.app, token=lambda: service_token)

    assert service_token not in repr(middleware)
