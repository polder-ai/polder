"""An unreadable export or a failed shard ends the run with exit code 1 (#509, #510).

The other exports are still ingested, the other shards are still built, and the database keeps
what it had for the export that failed. All exports are synthetic.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from polder_agent_confluence.cli import rebuild_index, run_pipeline
from polder_agent_confluence.fetcher.pdf_space_fetcher import PdfSpaceFetcher

_ENTITIES_XML = """<?xml version="1.0" encoding="UTF-8"?>
<hibernate-generic>
  <object class="Space"><id name="id">1</id><property name="key">HANDBOOK</property></object>
  <object class="Page"><id name="id">{page}</id><property name="title">Page</property></object>
</hibernate-generic>
"""


@pytest.fixture(autouse=True)
def _restore_logger() -> Iterator[None]:
    """setup_logging() opens a log file in tmp_path; an open one blocks cleanup on Windows."""
    loggers = [logging.getLogger(name) for name in ("confluence", "polder_sdk")]
    before = [(logger, logger.handlers[:], logger.level) for logger in loggers]
    yield
    for logger, handlers, level in before:
        for handler in logger.handlers[:]:
            if handler not in handlers:
                handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.fixture
def exports(tmp_path: Path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


def _config(tmp_path: Path) -> str:
    path = tmp_path / "config.yaml"
    config = {
        "storage": {"database_path": str(tmp_path / "confluence.db")},
        "embeddings": {"model": "test-model", "index_dir": str(tmp_path / "index")},
        "media": {"dir": str(tmp_path / "media")},
        "logging": {"level": "INFO", "format": "text", "file": str(tmp_path / "confluence.log")},
    }
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(path)


def _export(path: Path, xml: str) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("entities.xml", xml)


def _exit_code(tmp_path: Path, *extra: str) -> int:
    try:
        run_pipeline.main(
            ["--config", _config(tmp_path), "--exports-dir", str(tmp_path / "exports"), *extra]
        )
    except SystemExit as stop:
        return int(stop.code or 0)
    return 0


def _query(tmp_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(str(tmp_path / "confluence.db"))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_a_broken_zip_does_not_stop_the_next_one(tmp_path: Path, exports: Path) -> None:
    (exports / "a.zip").write_bytes(b"not a zip")
    _export(exports / "b.zip", _ENTITIES_XML.format(page=2))

    assert _exit_code(tmp_path, "--no-rebuild") == 1

    assert _query(tmp_path, "SELECT page_id FROM pages") == [("2",)]
    assert _query(tmp_path, "SELECT status, error_message FROM pipeline_runs") == [
        ("failed", "Sources not ingested: a.zip")
    ]
    assert list((exports / "unzipped").iterdir()) == []  # nothing left on disk


def test_a_zip_that_is_no_export_fails(tmp_path: Path, exports: Path) -> None:
    with zipfile.ZipFile(exports / "a.zip", "w") as zf:
        zf.writestr("readme.xml", "<x/>")

    assert _exit_code(tmp_path, "--no-rebuild") == 1
    assert _query(tmp_path, "SELECT * FROM spaces") == []


def test_a_cut_off_export_prunes_nothing(tmp_path: Path, exports: Path) -> None:
    _export(exports / "a.zip", _ENTITIES_XML.format(page=2))
    assert _exit_code(tmp_path, "--no-rebuild") == 0

    _export(exports / "a.zip", _ENTITIES_XML.format(page=3)[:-10])
    assert _exit_code(tmp_path, "--no-rebuild") == 1

    assert _query(tmp_path, "SELECT page_id FROM pages") == [("2",)]


def test_a_failed_pdf_space_exits_1(
    tmp_path: Path, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    space = {"key": "FIN", "name": "FIN", "method": "pdf", "status": "ok", "files": 1}
    (exports / "manifest.json").write_text(json.dumps({"spaces": [space]}), encoding="utf-8")
    (exports / "FIN").mkdir()

    def _broken(self: PdfSpaceFetcher, space: object) -> int:
        raise OSError("read error")

    monkeypatch.setattr(PdfSpaceFetcher, "_process_space", _broken)

    assert _exit_code(tmp_path, "--no-rebuild") == 1


def test_a_partial_run_still_rebuilds_the_index_once(
    tmp_path: Path, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (exports / "a.zip").write_bytes(b"not a zip")
    calls: list[str] = []
    monkeypatch.setattr(
        run_pipeline, "_run_rebuild_index", lambda config, **_kwargs: calls.append(config)
    )

    assert _exit_code(tmp_path) == 1
    assert len(calls) == 1


def test_a_failed_shard_exits_1_after_the_other_shards(
    tmp_path: Path, private_environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str] = []

    def _process(db: object, space_key: str, settings: object, force: bool) -> tuple:
        if space_key == "BAD":
            raise OSError("disk full")
        built.append(space_key)
        return "rebuild", 1, 0, 1

    monkeypatch.setattr(rebuild_index, "_process_space", _process)

    with pytest.raises(SystemExit) as stop:
        rebuild_index.main(["--config", _config(tmp_path), "--space", "BAD", "--space", "GOOD"])

    assert stop.value.code == 1
    assert built == ["GOOD"]
    log = (tmp_path / "confluence.log").read_text(encoding="utf-8")
    assert "1 of 2 shards failed: BAD" in log
