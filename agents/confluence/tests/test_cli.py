"""Console entry points: the rebuild subprocess command and loopback enforcement."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from polder_agent_confluence.cli import run_pipeline, run_server


def test_the_rebuild_runs_as_a_module_with_the_same_config() -> None:
    cmd = run_pipeline.rebuild_command("/srv/confluence/config.yaml")
    assert cmd == [
        sys.executable,
        "-m",
        "polder_agent_confluence.cli.rebuild_index",
        "--config",
        "/srv/confluence/config.yaml",
    ]
    assert run_pipeline.rebuild_command("c.yaml", force_full=True)[-1] == "--force-full"


def test_a_failed_rebuild_exits_with_its_code(monkeypatch, tmp_path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd=None, check=False):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 3)

    monkeypatch.setattr(run_pipeline.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as excinfo:
        run_pipeline._run_rebuild_index(str(tmp_path / "config.yaml"))
    assert excinfo.value.code == 3
    assert seen[0][1:3] == ["-m", run_pipeline.REBUILD_MODULE]


def test_the_server_refuses_a_non_loopback_host(
    monkeypatch, tmp_path: Path, private_environ
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(f"""
        logging: {{file: "{(tmp_path / "logs" / "c.log").as_posix()}"}}
    """),
        encoding="utf-8",
    )

    def no_serve(*args, **kwargs):
        raise AssertionError("uvicorn must not start on a routable address")

    monkeypatch.setattr("uvicorn.run", no_serve)
    with pytest.raises(SystemExit, match="loopback"):
        run_server.main(["--config", str(config), "--host", "0.0.0.0"])


def test_the_server_binds_to_the_configured_loopback_address(
    monkeypatch, tmp_path, private_environ
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(f"""
        server: {{host: "127.0.0.1", port: 8889}}
        logging: {{file: "{(tmp_path / "logs" / "c.log").as_posix()}"}}
    """),
        encoding="utf-8",
    )
    calls: list[dict] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.append(kwargs))

    run_server.main(["--config", str(config)])

    assert calls == [{"host": "127.0.0.1", "port": 8889}]


def test_an_unnamed_attachment_gets_a_neutral_placeholder_title() -> None:
    """The title lands in the chunk header, i.e. in the embedded text."""
    from polder_agent_confluence.cli.rebuild_index import _attachment_to_doc

    doc = _attachment_to_doc({"space_key": "DOC", "full_text": "Body"})
    assert doc["title"] == "(attachment)"
    assert doc["metadata"]["file_name"] == "(attachment)"
