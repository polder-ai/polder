"""The filesystem agent's server stays on loopback (#53).

- ``server.host`` and ``--host`` must be loopback addresses: anything else stops the process,
  as in the Confluence and Jira agents.
- The served app answers only requests whose ``Host`` names loopback: a page on another name
  that resolves to 127.0.0.1 (DNS rebinding) cannot search the documents through the browser.

``uvicorn.run`` is replaced, so nothing listens; the app it would serve is called directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.cli import run_server
from polder_agent_filesystem.config import load_config

CONFIG = """
domains:
  fallback_domain: "GENERAL"
  known:
    - key: "GENERAL"
      name: "General"
schedule:
  enabled: false
"""


def _config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG + extra, encoding="utf-8")
    return path


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.append((app, kwargs)))
    return calls


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10", "::"])
def test_the_config_refuses_a_server_host_that_is_not_loopback(tmp_path: Path, host: str) -> None:
    path = _config(tmp_path, f'server:\n  host: "{host}"\n')
    with pytest.raises(ValueError, match="loopback"):
        load_config(path)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_the_config_accepts_a_loopback_server_host(tmp_path: Path, host: str) -> None:
    path = _config(tmp_path, f'server:\n  host: "{host}"\n')
    assert load_config(path).server.host == host


def test_the_server_refuses_a_routable_host_argument(
    tmp_path: Path, served: list[tuple[Any, dict[str, Any]]]
) -> None:
    with pytest.raises(SystemExit, match="loopback"):
        run_server.main(["--config", str(_config(tmp_path)), "--host", "0.0.0.0"])
    assert served == []


def test_the_served_app_answers_only_loopback_host_names(
    tmp_path: Path, served: list[tuple[Any, dict[str, Any]]]
) -> None:
    run_server.main(["--config", str(_config(tmp_path))])
    [(app, kwargs)] = served
    assert kwargs["host"] == "127.0.0.1"

    client = TestClient(app)  # no lifespan: the scheduler is not started
    rebound = client.post("/search", json={"query": "q"}, headers={"host": "evil.example:3000"})
    assert rebound.status_code == 400
    assert client.get("/healthz", headers={"host": "evil.example:7777"}).status_code == 400

    # On loopback the request reaches the app: an empty body fails its validation (422).
    assert client.post("/search", json={}, headers={"host": "127.0.0.1:7777"}).status_code == 422
    assert client.get("/healthz", headers={"host": "localhost:7777"}).status_code == 200
