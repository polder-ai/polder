"""``polder_document_tools.cli`` serves the app behind the loopback Host check (#53).

A page on another name that resolves to 127.0.0.1 (DNS rebinding) sends its own name in
``Host``; the service answers it 400 before any route runs. ``uvicorn.run`` is replaced, so
nothing listens; the app it would serve is called directly, without its lifespan.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_document_tools import cli


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    apps: list[Any] = []
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: apps.append(app))
    return apps


def test_the_served_app_answers_only_loopback_host_names(served: list[Any]) -> None:
    cli.main()
    [app] = served
    assert app.app is cli.app  # the module's app itself is not changed

    client = TestClient(app)
    for host in ("evil.example:3000", "127.0.0.1.evil.example:8001", "192.0.2.10:8001"):
        assert client.post("/extract", json={}, headers={"host": host}).status_code == 400
    # On loopback the request reaches the app (/healthz: the only route without the token;
    # /extract: refused, since without the lifespan the app has no token).
    for host in ("127.0.0.1:8001", "localhost:8001", "[::1]:8001"):
        assert client.get("/healthz", headers={"host": host}).status_code == 200
        assert client.post("/extract", json={}, headers={"host": host}).status_code == 401
