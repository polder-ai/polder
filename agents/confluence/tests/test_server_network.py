"""The confluence agent's server answers only loopback Host names (#53).

A page on another name that resolves to 127.0.0.1 (DNS rebinding) sends its own name in
``Host``; the agent answers it 400 before ``/v1/search`` runs. ``uvicorn.run`` is replaced, so
nothing listens; the app it would serve is called directly, without its lifespan.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from polder_agent_confluence.cli import run_server


def test_the_served_app_answers_only_loopback_host_names(
    monkeypatch: Any, tmp_path: Path, private_environ: dict[str, str]
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(f"""
        server: {{host: "127.0.0.1", port: 8888}}
        logging: {{file: "{(tmp_path / "logs" / "agent.log").as_posix()}"}}
    """),
        encoding="utf-8",
    )
    served: list[Any] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: served.append(app))

    run_server.main(["--config", str(config)])

    [app] = served
    client = TestClient(app)
    for host in ("evil.example:3000", "evil.example:8888", "192.0.2.10:8888"):
        assert (
            client.post("/v1/search", json={"query": "q"}, headers={"host": host}).status_code
            == 400
        )
    # On loopback the request reaches the app: an empty body fails its validation (422).
    for host in ("127.0.0.1:8888", "localhost:8888", "[::1]:8888"):
        assert client.post("/v1/search", json={}, headers={"host": host}).status_code == 422
