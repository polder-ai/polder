"""The filesystem agent's server stays on loopback (#53).

- ``server.host`` and ``--host`` must be loopback addresses: anything else stops the process,
  as in the Confluence and Jira agents.
- The served app answers only requests whose ``Host`` names loopback: a page on another name
  that resolves to 127.0.0.1 (DNS rebinding) cannot search the documents through the browser.

``uvicorn.Server.run`` is replaced, so nothing listens; the app it would serve is called
directly. The same goes for the stop: the server's signal handler is called directly.
"""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from typing import Any

import pytest
import uvicorn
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
    """What main() would serve: (app, {"host", "port", "server"}) per call; nothing listens."""
    calls: list[tuple[Any, dict[str, Any]]] = []

    def run(self: uvicorn.Server, sockets: Any = None) -> None:
        config = self.config
        calls.append((config.app, {"host": config.host, "port": config.port, "server": self}))

    monkeypatch.setattr(uvicorn.Server, "run", run)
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
    rebound = client.post("/v1/search", json={"query": "q"}, headers={"host": "evil.example:3000"})
    assert rebound.status_code == 400
    assert client.get("/healthz", headers={"host": "evil.example:7777"}).status_code == 400

    # On loopback the request reaches the app: an empty body fails its validation (422).
    assert client.post("/v1/search", json={}, headers={"host": "127.0.0.1:7777"}).status_code == 422
    assert client.get("/healthz", headers={"host": "localhost:7777"}).status_code == 200


# --- stopping (rc.1 finding 1) -------------------------------------------------------------------


@pytest.fixture
def schedulers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every PipelineScheduler main() makes."""
    from polder_agent_filesystem.pipeline.scheduler import PipelineScheduler

    made: list[Any] = []
    original = PipelineScheduler.__init__

    def init(self: PipelineScheduler, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(PipelineScheduler, "__init__", init)
    return made


def test_the_stop_signal_stops_the_pipeline_run_and_the_calculations_at_once(
    tmp_path: Path, served: list[tuple[Any, dict[str, Any]]], schedulers: list[Any]
) -> None:
    """uvicorn runs the shutdown only after open connections end: the signal itself stops."""
    run_server.main(["--config", str(_config(tmp_path))])
    [(app, kwargs)] = served
    [scheduler] = schedulers
    calculation = app.app.state.projects.calculation
    server = kwargs["server"]
    assert not scheduler.stopping
    assert not calculation.stop_event.is_set()

    server.handle_exit(signal.SIGTERM, None)

    assert scheduler.stopping
    assert calculation.stop_event.is_set()
    assert server.should_exit  # and uvicorn stops as before
    # Open connections get a bounded wait, well below run-all's 20 s grace period.
    assert server.config.timeout_graceful_shutdown == run_server.GRACEFUL_SHUTDOWN_S < 20


def test_the_shutdown_stops_the_run_and_closes_the_database_when_the_projects_fail(
    tmp_path: Path,
    served: list[tuple[Any, dict[str, Any]]],
    schedulers: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polder_agent_filesystem.projects.api import ProjectsService
    from polder_agent_filesystem.storage.database import Database

    async def broken_shutdown(self: ProjectsService) -> None:
        raise RuntimeError("synthetic shutdown failure")

    closed: list[Database] = []
    original_close = Database.close

    def close(self: Database) -> None:
        closed.append(self)
        original_close(self)

    monkeypatch.setattr(ProjectsService, "shutdown", broken_shutdown)
    monkeypatch.setattr(Database, "close", close)
    run_server.main(["--config", str(_config(tmp_path))])
    [(app, _kwargs)] = served
    [scheduler] = schedulers
    inner = app.app

    async def lifespan() -> None:
        async with inner.router.lifespan_context(inner):
            pass

    with pytest.raises(RuntimeError, match="synthetic"):
        asyncio.run(lifespan())
    assert scheduler.stopping
    assert closed, "the database stayed open after a failed shutdown"
