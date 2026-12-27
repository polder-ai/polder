"""Console entry points: the rebuild subprocess command and loopback enforcement."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from polder_agent_confluence.cli import run_pipeline, run_server
from polder_agent_confluence.config import LoggingConfig
from polder_agent_confluence.logging_config import setup_logging
from polder_sdk.log_files import SharedRotatingFileHandler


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

    def fake_run(cmd, cwd=None):
        seen.append(cmd)
        return 3

    monkeypatch.setattr(run_pipeline, "run_child", fake_run)
    with pytest.raises(SystemExit) as excinfo:
        run_pipeline._run_rebuild_index(str(tmp_path / "config.yaml"))
    assert excinfo.value.code == 3
    assert seen[0][1:3] == ["-m", run_pipeline.REBUILD_MODULE]


#: Stands in for the index rebuild: writes its process id next to the configuration and waits.
_FAKE_REBUILD = """
import os, pathlib, sys, time
target = pathlib.Path(sys.argv[sys.argv.index("--config") + 1]).with_name("rebuild")
target.with_suffix(".tmp").write_text(str(os.getpid()), encoding="utf-8")
target.with_suffix(".tmp").replace(target.with_suffix(".pid"))
time.sleep(120)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_sigterm_to_the_pipeline_alone_ends_its_rebuild(
    tmp_path: Path, private_environ: dict[str, str]
) -> None:
    """The rebuild would otherwise go on without the pipeline that started it (#459)."""
    (tmp_path / "fake_rebuild.py").write_text(_FAKE_REBUILD, encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(f"""
            storage:
              database_path: "{(tmp_path / "confluence.db").as_posix()}"
            logging:
              file: "{(tmp_path / "confluence.log").as_posix()}"
        """),
        encoding="utf-8",
    )
    code = (
        "import sys\n"
        "from polder_agent_confluence.cli import run_pipeline\n"
        "run_pipeline.REBUILD_MODULE = 'fake_rebuild'\n"
        "run_pipeline.main(['--config', sys.argv[1], '--rebuild-only'])\n"
    )
    pipeline = subprocess.Popen(
        [sys.executable, "-c", code, str(config)],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        process_group=0,
    )
    pid_file = tmp_path / "rebuild.pid"
    try:
        deadline = time.monotonic() + 60
        while not pid_file.exists():
            assert time.monotonic() < deadline, "the rebuild did not start"
            time.sleep(0.05)
        pipeline.terminate()  # this process only, not its group
        assert pipeline.wait(30) == -signal.SIGTERM
        # The group is empty once the rebuild ended too (and its new parent reaped it).
        while _group_runs(pipeline.pid):
            assert time.monotonic() < deadline, "the rebuild outlived the pipeline"
            time.sleep(0.05)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pipeline.pid, signal.SIGKILL)
        pipeline.wait()


def _group_runs(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def test_the_log_file_rotates_with_the_shared_handler(tmp_path: Path) -> None:
    """The server and an index rebuild write to one file (#525)."""
    logger = logging.getLogger("confluence")
    sdk_logger = logging.getLogger("polder_sdk")
    before, sdk_before, sdk_level = logger.handlers[:], sdk_logger.handlers[:], sdk_logger.level
    setup_logging(LoggingConfig(file=str(tmp_path / "confluence.log")))
    added = [h for h in logger.handlers if h not in before]
    try:
        assert any(isinstance(h, SharedRotatingFileHandler) for h in added)
    finally:
        for handler in added:
            logger.removeHandler(handler)
            handler.close()
        sdk_logger.handlers[:] = sdk_before
        sdk_logger.setLevel(sdk_level)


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
