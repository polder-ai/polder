"""Tests for ingest hardening.

Covers:
    - a run that finds no export ZIPs while the database already holds issues
      is a warning with exit code 2, not a silent success;
    - per-run media counters, one summary line per pipeline run;
    - the index rebuild logs through the agent's own logging setup, so the
      embedding work leaves a trace in the agent log file;
    - --dry-run opens the database read-only and writes nothing at all.

Everything runs on synthetic fixtures: a generated mini backup ZIP and a
throwaway SQLite file. No export or runtime data is touched.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_agent_jira.cli import rebuild_index, run_pipeline
from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.fetcher.base import DROP_REASONS, MediaCounters
from polder_agent_jira.fetcher.zip_fetcher import ZipFetcher
from polder_agent_jira.pipeline.orchestrator import Orchestrator
from polder_agent_jira.storage.database import Database
from polder_sdk.log_files import SharedRotatingFileHandler

PROJECT_ID = "10000"
ISSUE_ID = "20001"


def _noise_png(width: int, height: int, seed: int = 7) -> bytes:
    """Deterministic incompressible PNG — byte size tracks width*height*3."""
    from PIL import Image

    raw = random.Random(seed).randbytes(width * height * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buf, format="PNG")
    return buf.getvalue()


# One attachment per drop reason, plus one that must survive every filter
# and one that is declared in the XML but absent from the archive.
_ATTACHMENTS = [
    ("30001", "screen_shot.png", "image/png"),  # harvested
    ("30002", "icon.png", "image/png"),  # min_bytes
    ("30003", "divider.png", "image/png"),  # min_dimensions
    ("30004", "poster.png", "image/png"),  # max_bytes
    ("30005", "spec.pdf", "application/pdf"),  # non_image_mime
    ("30006", "scan.tiff", "image/tiff"),  # allowed_ext
    ("30007", "ghost.png", "image/png"),  # missing from the ZIP
]

_ENTITIES_XML = (
    f"""<?xml version="1.0" encoding="UTF-8"?>
<entity-engine-xml>
  <Project id="{PROJECT_ID}" key="TEST" name="Test project" lead="alice"/>
  <IssueType id="1" name="Bug"/>
  <Status id="1" name="Open"/>
  <Priority id="3" name="Medium"/>
  <Issue id="{ISSUE_ID}" key="TEST-1" project="{PROJECT_ID}" type="1" status="1"
         priority="3" reporter="alice" assignee="bob"
         summary="Error when saving" description="See the attachment."
         created="2026-01-01 10:00:00.0" updated="2026-01-02 11:00:00.0"/>
"""
    + "".join(
        f'  <FileAttachment id="{aid}" issue="{ISSUE_ID}" filename="{name}" mimetype="{mime}"/>\n'
        for aid, name, mime in _ATTACHMENTS
    )
    + "</entity-engine-xml>\n"
)


def _build_backup_zip(target_dir: Path, payload_overrides: dict[str, bytes] | None = None) -> Path:
    """Synthetic Jira system-backup ZIP exercising every harvest filter.

    ``payload_overrides`` swaps the bytes behind one attachment id, so a test
    can keep the whole fixture and vary only the case it is about.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir / "backup-test.zip"
    payloads = {
        "30001": _noise_png(120, 120, seed=1),  # ~43 KB, 120x120  -> kept
        "30002": _noise_png(24, 24, seed=2),  # ~1.7 KB          -> min_bytes
        "30003": _noise_png(320, 16, seed=3),  # ~15 KB, h=16     -> min_dimensions
        "30004": _noise_png(200, 200, seed=4),  # ~120 KB          -> max_bytes
        "30005": b"%PDF-1.4\n" + b"x" * 20000,  # not an image
        "30006": _noise_png(120, 120, seed=6),  # image/tiff mime  -> allowed_ext
        # "30007" deliberately absent from the archive.
    }
    payloads.update(payload_overrides or {})
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("entities.xml", _ENTITIES_XML)
        for attachment_id, data in payloads.items():
            zf.writestr(
                f"attachments/{PROJECT_ID}/{ISSUE_ID}/{attachment_id}",
                data,
            )
    return zip_path


def _settings(media_root: Path, **media_overrides) -> Settings:
    defaults = dict(min_bytes=5120, max_bytes=60000, min_dimensions=64)
    defaults.update(media_overrides)
    return Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(media_root), **defaults),
    )


@pytest.fixture(autouse=True)
def restore_jira_logger() -> Iterator[None]:
    """The pipeline and rebuild commands call setup_logging(); undo their handlers.

    Autouse so a leaked RotatingFileHandler never keeps a tmp_path log file
    open — on Windows that blocks pytest's temp-directory cleanup.
    """
    loggers = [logging.getLogger(name) for name in ("jira", "polder_sdk")]
    before = [(logger, logger.handlers[:], logger.level) for logger in loggers]
    yield
    for logger, handlers, level in before:
        for handler in logger.handlers[:]:
            if handler not in handlers:
                handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def fake_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace Tesseract with a stub so no binary is required."""
    import pytesseract

    monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **k: "TEXT")
    monkeypatch.setattr("polder_agent_jira.fetcher.zip_fetcher._TESS_VERSION", "5.0.0-test")


def _seed_issue(database: Database, issue_key: str = "OLD-1") -> None:
    database.upsert_project("OLD", "Old project")
    database.upsert_issue(
        project_key="OLD",
        issue_key=issue_key,
        summary="Existing",
        full_text="text",
        extraction_version=1,
    )


# --------------------------------------------------------------------------
# The silent no-op
# --------------------------------------------------------------------------


def test_no_zips_with_populated_db_warns_and_flags(
    tmp_path: Path,
    db: Database,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_issue(db)
    exports = tmp_path / "exports"
    exports.mkdir()

    fetcher = ZipFetcher(_settings(tmp_path / "media"), db, exports_dir=exports)
    with caplog.at_level(logging.INFO, logger="jira"):
        assert fetcher.fetch() == {}

    assert fetcher.silent_noop is True
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    # The code names an absolute path as given; resolve() can change its case on Windows.
    assert str(exports) in message, "the searched path must be named"
    assert "1 issues" in message, "the number of already known issues must be named"


def test_missing_exports_dir_is_treated_as_no_sources(
    tmp_path: Path,
    db: Database,
) -> None:
    _seed_issue(db)
    fetcher = ZipFetcher(
        _settings(tmp_path / "media"),
        db,
        exports_dir=tmp_path / "nope",
    )
    assert fetcher.fetch() == {}
    assert fetcher.silent_noop is True


def test_no_zips_with_empty_db_is_not_a_noop(
    tmp_path: Path,
    db: Database,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A first run on a fresh machine is legitimately empty — no warning."""
    exports = tmp_path / "exports"
    exports.mkdir()

    fetcher = ZipFetcher(_settings(tmp_path / "media"), db, exports_dir=exports)
    with caplog.at_level(logging.INFO, logger="jira"):
        assert fetcher.fetch() == {}

    assert fetcher.silent_noop is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_orchestrator_maps_noop_onto_warning_status(tmp_path: Path, db: Database) -> None:
    _seed_issue(db)
    result = Orchestrator(_settings(tmp_path / "media"), db).run(
        exports_dir=tmp_path / "exports",
    )
    assert result.status == "warning"
    assert result.issues_ingested == 0


def test_orchestrator_stays_ok_on_an_empty_database(tmp_path: Path, db: Database) -> None:
    result = Orchestrator(_settings(tmp_path / "media"), db).run(
        exports_dir=tmp_path / "exports",
    )
    assert result.status == "ok"


# --------------------------------------------------------------------------
# Media counters
# --------------------------------------------------------------------------


def test_counters_tally_every_filter_reason(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)

    fetcher = ZipFetcher(_settings(tmp_path / "media"), db, exports_dir=exports)
    fetcher.fetch()
    counters = fetcher.media_counters

    assert counters.harvested == 1
    assert counters.ocr_ran == 1
    assert counters.ocr_cache_hits == 0
    assert counters.members_missing == 1
    assert counters.store_errors == 0
    assert counters.dropped == {
        "min_bytes": 1,
        "min_dimensions": 1,
        "max_bytes": 1,
        "max_pixels": 0,
        "undecodable": 0,
        "allowed_ext": 1,
        "non_image_mime": 1,
        "magic_mismatch": 0,
    }
    assert counters.dropped_total == 5


def test_pixel_ceiling_refuses_what_the_byte_filters_would_allow(
    tmp_path: Path,
    db: Database,
    fake_ocr,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """max_bytes and max_pixels answer different questions.

    The 120x120 screenshot is ~43 KB and clears every byte filter; it is the
    pixel count that decides what decoding it costs. 10_000 sits between the
    5_120 pixels of the divider (which must still be rejected by
    min_dimensions, proving the guard runs BEFORE it and lets it through) and
    the 14_400 of the screenshot.
    """
    exports = tmp_path / "exports"
    _build_backup_zip(exports)

    fetcher = ZipFetcher(_settings(tmp_path / "media", max_pixels=10_000), db, exports_dir=exports)
    with caplog.at_level(logging.WARNING, logger="jira"):
        fetcher.fetch()

    counters = fetcher.media_counters
    assert counters.harvested == 0
    assert counters.dropped["max_pixels"] == 1
    assert counters.dropped["min_dimensions"] == 1
    assert any("reason=max_pixels" in r.getMessage() for r in caplog.records), (
        "the operator has to be able to see WHICH image was refused"
    )


def test_undecodable_raster_is_refused_instead_of_stored(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """Fail closed: PNG magic without a readable header means no harvest.

    This branch used to fall through to the store, because min_dimensions sat
    behind an `is not None` check on the probe result -- so a truncated header
    or a decompression bomb, the two cases that most deserve refusing, were
    exactly the ones that got in and went on to Tesseract.
    """
    exports = tmp_path / "exports"
    _build_backup_zip(
        exports,
        payload_overrides={
            "30001": b"\x89PNG\r\n\x1a\n" + b"\x00" * 20_000,
        },
    )

    fetcher = ZipFetcher(_settings(tmp_path / "media"), db, exports_dir=exports)
    fetcher.fetch()

    counters = fetcher.media_counters
    assert counters.harvested == 0
    assert counters.dropped["undecodable"] == 1


def test_counter_summary_names_every_reason() -> None:
    counters = MediaCounters()
    counters.harvested = 3
    counters.ocr_ran = 1
    counters.ocr_cache_hits = 2
    counters.drop("min_bytes")

    line = counters.format_summary()
    for reason in DROP_REASONS:
        assert f"{reason}=" in line
    assert "3 harvested" in line
    assert "1 OCR'd" in line
    assert "2 OCR cache hits" in line
    assert "1 dropped" in line

    with pytest.raises(ValueError, match="unknown drop reason"):
        counters.drop("made-up-reason")


def test_orchestrator_logs_one_media_summary_per_run(
    tmp_path: Path,
    db: Database,
    fake_ocr,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)

    with caplog.at_level(logging.INFO, logger="jira"):
        result = Orchestrator(_settings(tmp_path / "media"), db).run(exports_dir=exports)

    summaries = [
        r.getMessage()
        for r in caplog.records
        if r.name == "jira.pipeline.orchestrator" and "media harvest:" in r.getMessage()
    ]
    assert len(summaries) == 1, "exactly one run-level summary line"
    assert "1 harvested" in summaries[0]
    assert "5 dropped" in summaries[0]
    assert result.media.harvested == 1


# --------------------------------------------------------------------------
# Read-only dry run
# --------------------------------------------------------------------------


def _fingerprint(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return hashlib.sha256(path.read_bytes()).hexdigest(), stat.st_size, stat.st_mtime_ns


def _populated_db(path: Path) -> None:
    database = Database(path)
    database.initialize()
    _seed_issue(database, "OLD-1")
    database.close()


def test_read_only_initialize_refuses_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "jira.db"
    _populated_db(db_path)

    database = Database(db_path)
    database.initialize(read_only=True)
    try:
        assert database.read_only is True
        assert database.count_issues() == 1
        with pytest.raises(sqlite3.OperationalError):
            database.start_pipeline_run(source="zip")
    finally:
        database.close()


def test_read_only_initialize_rejects_a_missing_database(tmp_path: Path) -> None:
    database = Database(tmp_path / "absent.db")
    with pytest.raises(FileNotFoundError):
        database.initialize(read_only=True)
    assert not (tmp_path / "absent.db").exists()


def test_read_only_initialize_skips_the_schema(tmp_path: Path) -> None:
    """No DDL at all: an empty file stays empty instead of gaining tables."""
    db_path = tmp_path / "empty.db"
    sqlite3.connect(str(db_path)).close()

    database = Database(db_path)
    database.initialize(read_only=True)
    try:
        tables = (
            database._get_conn()
            .execute(
                "SELECT name FROM sqlite_master WHERE type='table'",
            )
            .fetchall()
        )
    finally:
        database.close()
    assert tables == []


def test_dry_run_leaves_the_database_byte_identical(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    db_path = tmp_path / "jira.db"
    _populated_db(db_path)
    before = _fingerprint(db_path)

    config_path = _write_config(tmp_path, db_path)
    assert run_pipeline.main(["--config", str(config_path), "--dry-run"]) == 0

    assert _fingerprint(db_path) == before, "--dry-run must not rewrite the database"

    out = capsys.readouterr().out
    assert "read-only" in out
    assert "Issues in DB: 1" in out

    # And no bookkeeping row was recorded.
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_dry_run_does_not_create_a_missing_database(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    db_path = tmp_path / "data" / "jira.db"
    config_path = _write_config(tmp_path, db_path)

    assert run_pipeline.main(["--config", str(config_path), "--dry-run"]) == 0
    assert not db_path.exists()
    assert "does not exist yet" in capsys.readouterr().out


def test_dry_run_help_says_it_writes_nothing(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit):
        run_pipeline.main(["--help"])

    assert "WRITES NOTHING" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Exit codes of the pipeline command
# --------------------------------------------------------------------------


def _write_config(tmp_path: Path, db_path: Path) -> Path:
    """Minimal configuration pointing at throwaway paths inside tmp_path."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "storage:\n"
        f'  database_path: "{db_path.as_posix()}"\n'
        "embeddings:\n"
        '  model: "test-model"\n'
        '  device: "cpu"\n'
        "media:\n"
        "  enabled: false\n"
        "logging:\n"
        '  level: "INFO"\n'
        '  format: "text"\n'
        f'  file: "{(tmp_path / "jira.log").as_posix()}"\n',
        encoding="utf-8",
    )
    return config_path


def test_run_pipeline_exits_2_when_exports_vanished(tmp_path: Path) -> None:
    db_path = tmp_path / "jira.db"
    _populated_db(db_path)
    exports = tmp_path / "exports"
    exports.mkdir()

    assert (
        run_pipeline.main(
            [
                "--config",
                str(_write_config(tmp_path, db_path)),
                "--exports-dir",
                str(exports),
                "--no-rebuild",
            ]
        )
        == 2
    )


def test_run_pipeline_exits_0_on_a_genuinely_empty_database(tmp_path: Path) -> None:
    db_path = tmp_path / "jira.db"
    exports = tmp_path / "exports"
    exports.mkdir()

    assert (
        run_pipeline.main(
            [
                "--config",
                str(_write_config(tmp_path, db_path)),
                "--exports-dir",
                str(exports),
                "--no-rebuild",
            ]
        )
        == 0
    )


def test_run_pipeline_reads_the_exports_dir_from_the_configuration(tmp_path: Path) -> None:
    """Without --exports-dir, pipeline.exports_dir (anchored to the config) is searched."""
    db_path = tmp_path / "jira.db"
    _populated_db(db_path)
    (tmp_path / "exports").mkdir()
    config = _write_config(tmp_path, db_path)
    config.write_text(
        config.read_text(encoding="utf-8") + 'pipeline:\n  exports_dir: "exports"\n',
        encoding="utf-8",
    )

    assert run_pipeline.main(["--config", str(config), "--no-rebuild"]) == 2


def test_the_rebuild_runs_as_a_module_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No script path: the child interpreter imports the installed package."""
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str]) -> int:
        calls.append(cmd)
        return 0

    monkeypatch.setattr(run_pipeline, "run_child", _fake_run)
    config = str(tmp_path / "config.yaml")

    assert run_pipeline.run_rebuild_subprocess(config, force_full=True) == 0
    assert calls[0][1:] == [
        "-m",
        "polder_agent_jira.cli.rebuild_index",
        "--config",
        config,
        "--force-full",
    ]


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
    config = _write_config(tmp_path, tmp_path / "jira.db")
    code = (
        "import sys\n"
        "from polder_agent_jira.cli import run_pipeline\n"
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


# --------------------------------------------------------------------------
# The index rebuild writes to the agent log, not only to the console
# --------------------------------------------------------------------------


def test_rebuild_index_logs_to_the_agent_log_file(
    tmp_path: Path, private_environ: dict[str, str]
) -> None:
    """With logging.basicConfig() an hour of embedding would leave no trace at all."""
    # An issue-free database keeps --force-full at zero shards, so the run
    # exercises the plan + summary logging without loading FAISS or a model.
    db_path = tmp_path / "jira.db"
    Database(db_path).initialize()
    log_path = tmp_path / "jira.log"

    rebuild_index.main(["--config", str(_write_config(tmp_path, db_path)), "--force-full"])

    for handler in logging.getLogger("jira").handlers:
        handler.flush()

    assert any(isinstance(h, SharedRotatingFileHandler) for h in logging.getLogger("jira").handlers)
    assert log_path.is_file()
    contents = log_path.read_text(encoding="utf-8")
    assert "[plan] --force-full: 0 shards rebuilding" in contents
    assert "=== Summary ===" in contents
    assert "TOTAL" in contents


# --------------------------------------------------------------------------
# An unreadable export or a failed shard ends the run with exit code 1
# --------------------------------------------------------------------------

_COMMENT = f'  <Action id="40001" issue="{ISSUE_ID}" type="comment" body="Fixed it\x07 here"/>\n'
_COMMENTED_XML = _ENTITIES_XML.replace("</entity-engine-xml>", f"{_COMMENT}</entity-engine-xml>")


def _zip(path: Path, **members: str) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in members.items():
            zf.writestr(f"{name}.xml", content)


def _run_exports(tmp_path: Path) -> int:
    config = _write_config(tmp_path, tmp_path / "jira.db")
    exports = str(tmp_path / "exports")
    return run_pipeline.main(["--config", str(config), "--exports-dir", exports, "--no-rebuild"])


def _query(tmp_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(str(tmp_path / "jira.db"))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_a_broken_zip_does_not_stop_the_next_one(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "a.zip").write_bytes(b"not a zip")
    _zip(exports / "b.zip", entities=_ENTITIES_XML)

    assert _run_exports(tmp_path) == 1

    assert _query(tmp_path, "SELECT issue_key FROM issues") == [("TEST-1",)]
    assert _query(tmp_path, "SELECT status, error_message FROM pipeline_runs") == [
        ("failed", "Exports not ingested: a.zip")
    ]


def test_a_zip_without_entities_xml_exits_1(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    _zip(exports / "a.zip", activeobjects="<backup/>")

    assert _run_exports(tmp_path) == 1


def test_a_cut_off_export_leaves_the_issue_unchanged(tmp_path: Path) -> None:
    """The control byte in the comment also pins that a complete export still loads."""
    exports = tmp_path / "exports"
    exports.mkdir()
    _zip(exports / "a.zip", entities=_COMMENTED_XML)
    assert _run_exports(tmp_path) == 0
    before = _query(tmp_path, "SELECT full_text FROM issues")
    assert "Fixed it  here" in before[0][0]

    _zip(exports / "a.zip", entities=_COMMENTED_XML[: _COMMENTED_XML.index("  <Action")])
    assert _run_exports(tmp_path) == 1

    assert _query(tmp_path, "SELECT full_text FROM issues") == before


def test_a_partial_run_still_rebuilds_the_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "a.zip").write_bytes(b"not a zip")
    calls: list[str] = []

    def _rebuild(config_path: str, *, force_full: bool = False) -> int:
        calls.append(config_path)
        return 0

    monkeypatch.setattr(run_pipeline, "run_rebuild_subprocess", _rebuild)
    config = _write_config(tmp_path, tmp_path / "jira.db")

    assert run_pipeline.main(["--config", str(config), "--exports-dir", str(exports)]) == 1
    assert len(calls) == 1


def test_a_failed_shard_exits_1_after_the_other_shards(
    tmp_path: Path,
    private_environ: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[str] = []

    def _process(db: Database, project_key: str, settings: Settings, force: bool) -> tuple:
        if project_key == "BAD":
            raise OSError("disk full")
        built.append(project_key)
        return "rebuild", 1, 0, 1

    monkeypatch.setattr(rebuild_index, "_process_project", _process)
    config = _write_config(tmp_path, tmp_path / "jira.db")

    with pytest.raises(SystemExit) as stop:
        rebuild_index.main(["--config", str(config), "--project", "BAD", "--project", "GOOD"])

    assert stop.value.code == 1
    assert built == ["GOOD"]
    log = (tmp_path / "jira.log").read_text(encoding="utf-8")
    assert "1 of 2 shards failed: BAD" in log


@pytest.mark.parametrize("newest", ["a.zip", "b.zip"])
def test_the_newest_backup_wins_whatever_its_name(tmp_path: Path, newest: str) -> None:
    """Of an issue in two backups the one from the newest file stays (#532)."""
    exports = tmp_path / "exports"
    for name in ("a.zip", "b.zip"):
        exports.mkdir(exist_ok=True)
        path = exports / name
        summary = "newest" if name == newest else "older"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("entities.xml", _ENTITIES_XML.replace("Error when saving", summary))
        when = 1_800_000_000 + (name == newest)
        os.utime(path, (when, when))
    db = Database(":memory:")
    db.initialize()

    ZipFetcher(_settings(tmp_path / "media", enabled=False), db, exports_dir=exports).fetch()

    assert [i["summary"] for i in db.get_issues_with_text_for_project("TEST")] == ["newest"]
    db.close()


def _backup(path: Path, summary: str, updated: str, when: int) -> None:
    text = _ENTITIES_XML.replace("Error when saving", summary)
    text = text.replace("2026-01-02 11:00:00.0", updated)
    _build_backup_zip(path.parent / "build").replace(path)
    with zipfile.ZipFile(path) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in {**members, "entities.xml": text}.items():
            zf.writestr(name, data)
    os.utime(path, (1_800_000_000 + when,) * 2)


def test_an_older_backup_next_to_a_broken_one_restores_no_old_text(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    db = Database(":memory:")
    db.initialize()

    def _fetch() -> ZipFetcher:
        fetcher = ZipFetcher(_settings(tmp_path / "media"), db, exports_dir=exports)
        fetcher.fetch()
        return fetcher

    def _summaries() -> list[str]:
        return [i["summary"] for i in db.get_issues_with_text_for_project("TEST")]

    _backup(exports / "new.zip", "new", "2026-02-01 09:00:00.0", 2)
    _fetch()
    assert db.get_media_for_issue("TEST-1")
    db._get_conn().execute("DELETE FROM media_refs")
    _backup(exports / "old.zip", "old", "2026-01-31 23:00:00.0", 1)
    (exports / "new.zip").write_bytes(b"not a zip")

    fetcher = _fetch()

    assert fetcher.failed_sources == ["new.zip"]
    assert _summaries() == ["new"]
    assert db.get_media_for_issue("TEST-1") == []  # nor its old images

    # The same state is read again (for a new extraction version), and so is a later one.
    _backup(exports / "new.zip", "same time", "2026-02-01 09:00:00.0", 3)
    _fetch()
    assert _summaries() == ["same time"]
    _backup(exports / "new.zip", "later", "2026-02-01 09:00:00.5", 4)
    _fetch()
    assert _summaries() == ["later"]
    db.close()
