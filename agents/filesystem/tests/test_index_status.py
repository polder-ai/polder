"""Indexing progress (#225): the run row as the shared record, and GET /status's ``index`` block.

Offline and synthetic: temporary databases, a fake ``pid_alive``, and the rebuild and pipeline
commands run in-process with their heavy parts replaced.
"""

from __future__ import annotations

import os
import sqlite3
from types import SimpleNamespace

import pytest

from polder_agent_filesystem.config import (
    MediaConfig,
    Settings,
    SourceRootConfig,
    SourcesConfig,
    load_config,
)
from polder_agent_filesystem.pipeline.progress import (
    REBUILD_INTERRUPTED_REASON,
    ProgressWriter,
    failure_detail,
    index_status,
    record_rebuild_exit,
)
from polder_agent_filesystem.storage.database import INTERRUPTED_REASON, Database
from polder_agent_filesystem.storage.models import (
    ClassificationResult,
    PipelineRunResult,
    ScannedFile,
)

PIPELINE_PID = 4242
REBUILD_PID = 4343


def _alive(*pids: int):
    """A fake pid_alive that knows exactly these processes."""
    return lambda pid: pid in pids


NOBODY = _alive()


@pytest.fixture
def db():
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.sources = SourcesConfig(
        roots=[
            SourceRootConfig(key="docs", path=str(tmp_path / "docs")),
            SourceRootConfig(key="old", path=str(tmp_path / "old"), enabled=False),
            SourceRootConfig(key="", path=str(tmp_path / "unnamed")),
        ]
    )
    return s


def _run(db: Database, pid: int = PIPELINE_PID) -> int:
    return db.start_run(pid, pid_alive=NOBODY)


def _done(files_failed: int = 0) -> PipelineRunResult:
    return PipelineRunResult(status="done", files_scanned=5, files_failed=files_failed)


# --- index_status ------------------------------------------------------------------------------


def test_no_runs_yet_gives_the_roots_and_no_run(db, settings, tmp_path):
    status = index_status(db, settings, NOBODY)

    assert status == {
        "roots": [
            {"key": "docs", "path": str(tmp_path / "docs")},
            {"key": "root-3", "path": str(tmp_path / "unnamed")},
        ],
        "run": None,
        "files_to_retry": 0,
        "files_unclassified": 0,
        "ocr_available": False,
        "ocr_switch": "off",
    }


def test_the_block_counts_the_files_a_retry_would_parse_again(db, settings):
    """``files_to_retry``: the files whose last parse failed (issue #402)."""
    scanned = ScannedFile(
        root_key="docs",
        abspath="/srv/share/broken.docx",
        relpath="broken.docx",
        extension="docx",
        size_bytes=321,
        mtime=2000.0,
    )
    fid = db.insert_file(scanned, "hash-1")
    db.mark_error(fid, "parse failed", 6, 321, 2000.0, "hash-1")

    assert index_status(db, settings, NOBODY)["files_to_retry"] == 1


def test_the_block_counts_the_files_waiting_for_the_classifier(db, settings):
    """``files_unclassified`` (issue #401): active files with text and no classification."""

    def parsed(name: str, root_key: str = "docs") -> int:
        sf = ScannedFile(
            root_key=root_key,
            abspath=f"/srv/share/{name}",
            relpath=name,
            extension="txt",
            size_bytes=10,
            mtime=1.0,
        )
        fid = db.insert_file(sf, f"hash-{name}")
        db.update_after_parse(fid, "synthetic text", 1, 10, 1.0, f"hash-{name}")
        return fid

    classified = parsed("classified.txt")
    db.update_after_classify(classified, ClassificationResult(domain="FINANCE", confidence=0.9), 1)
    pending = parsed("pending.txt")
    db.mark_classification_pending(pending, "GENERAL")
    parsed("parsed-only.txt")  # a run that ended between parse and classify
    parsed("gone.txt", root_key="old")
    db.mark_missing("old", set())  # no longer on disk
    failed = db.insert_file(
        ScannedFile(
            root_key="docs",
            abspath="/srv/share/broken.docx",
            relpath="broken.docx",
            extension="docx",
            size_bytes=321,
            mtime=2000.0,
        ),
        "hash-1",
    )
    db.mark_error(failed, "parse failed", 6, 321, 2000.0, "hash-1")

    assert index_status(db, settings, NOBODY)["files_unclassified"] == 2


def test_a_finished_run_says_how_many_files_it_left_for_the_classifier(db, settings):
    """``run.files_unclassified`` (issue #401); a run of an earlier release does not say."""
    run_id = _run(db)
    assert "files_unclassified" not in index_status(db, settings, _alive(PIPELINE_PID))["run"]

    result = _done()
    result.files_unclassified = 3
    db.finish_run(run_id, result)
    assert index_status(db, settings, NOBODY)["run"]["files_unclassified"] == 3

    db._execute("UPDATE pipeline_runs SET files_unclassified = NULL")
    assert "files_unclassified" not in index_status(db, settings, NOBODY)["run"]


def test_a_running_run_with_a_live_process_reports_its_phase_and_counters(db, settings):
    run_id = _run(db)
    db.update_progress(run_id, "parse", 120, 800, 3)

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert run["id"] == run_id
    assert run["state"] == "running"
    assert run["phase"] == "parse"
    assert (run["files_done"], run["files_total"], run["files_failed"]) == (120, 800, 3)
    assert run["ended_at"] is None
    assert run["error"] is None
    assert run["started_at"].endswith("+00:00")  # ISO 8601 with an offset


def test_the_scan_phase_has_no_file_counters(db, settings):
    _run(db)

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert (run["state"], run["phase"]) == ("running", "scan")
    assert run["files_done"] is None
    assert run["files_total"] is None


def test_a_running_row_whose_process_is_gone_is_interrupted(db, settings):
    run_id = _run(db)
    db.update_progress(run_id, "classify", 10, 20, 0)

    run = index_status(db, settings, NOBODY)["run"]

    assert run["state"] == "interrupted"
    assert run["phase"] is None
    assert run["files_done"] is None
    assert run["error"] == INTERRUPTED_REASON


def test_a_finished_run_without_a_rebuild(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, _done(files_failed=2))

    run = index_status(db, settings, NOBODY)["run"]

    assert run["state"] == "finished"
    assert run["phase"] is None
    assert run["files_failed"] == 2
    assert run["ended_at"] is not None
    assert run["error"] is None


def test_a_failed_run_carries_its_short_reason(db, settings):
    run_id = _run(db)
    db.finish_run(
        run_id,
        PipelineRunResult(status="failed", error_message="Indexing failed during the parse step"),
    )

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert run["state"] == "failed"
    assert run["phase"] is None
    assert run["error"] == "Indexing failed during the parse step"


def test_the_error_is_capped_at_500_characters(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, PipelineRunResult(status="failed", error_message="x" * 2000))

    assert len(index_status(db, settings, NOBODY)["run"]["error"]) == 500


def test_a_pending_rebuild_keeps_the_run_running_in_the_embed_phase(db, settings):
    run_id = _run(db)
    db.update_progress(run_id, "classify", 20, 20, 0)
    db.finish_run(run_id, _done(), rebuild_follows=True)

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert (run["state"], run["phase"]) == ("running", "embed")
    assert run["files_done"] is None
    assert run["files_total"] is None
    assert run["ended_at"] is None


def test_a_pending_rebuild_whose_pipeline_died_is_interrupted(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)

    run = index_status(db, settings, NOBODY)["run"]

    assert run["state"] == "interrupted"
    assert run["error"] == INTERRUPTED_REASON


def test_a_running_rebuild_follows_the_rebuild_process(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    db.set_rebuild(run_id, "running", pid=REBUILD_PID)

    running = index_status(db, settings, _alive(REBUILD_PID))["run"]
    dead = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert (running["state"], running["phase"]) == ("running", "embed")
    assert dead["state"] == "interrupted"
    assert dead["error"] == REBUILD_INTERRUPTED_REASON


def test_a_finished_rebuild_finishes_the_run(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    db.set_rebuild(run_id, "running", pid=REBUILD_PID)
    db.set_rebuild(run_id, "done")

    run = index_status(db, settings, NOBODY)["run"]

    assert run["state"] == "finished"
    assert run["ended_at"] is not None


def test_a_failed_rebuild_fails_the_run(db, settings):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    db.set_rebuild(run_id, "failed", "1 of 3 shards failed to rebuild.")

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert run["state"] == "failed"
    assert run["error"] == "1 of 3 shards failed to rebuild."


def test_the_newest_run_is_the_one_reported(db, settings):
    first = _run(db)
    db.finish_run(first, _done())
    second = _run(db)

    run = index_status(db, settings, _alive(PIPELINE_PID))["run"]

    assert run["id"] == second
    assert run["state"] == "running"


# --- ProgressWriter -----------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_progress_is_throttled_but_phase_changes_and_phase_ends_are_written(db):
    run_id = _run(db)
    clock = _Clock()
    writer = ProgressWriter(db, run_id, interval_s=2.0, clock=clock)

    assert writer.update("parse", 0, 10, 0) is True  # new phase
    clock.now += 0.5
    assert writer.update("parse", 1, 10, 0) is False  # throttled
    assert db.get_run(run_id)["files_done"] == 0
    clock.now += 2.0
    assert writer.update("parse", 2, 10, 1) is True  # interval elapsed
    assert writer.update("parse", 10, 10, 1) is True  # last file of the phase
    assert writer.update("classify", 0, 9, 1) is True  # phase change, no time passed
    assert writer.phase == "classify"

    row = db.get_run(run_id)
    assert (row["phase"], row["files_done"], row["files_total"], row["files_failed"]) == (
        "classify",
        0,
        9,
        1,
    )


def test_progress_never_reopens_an_ended_run(db):
    run_id = _run(db)
    db.finish_run(run_id, _done())

    db.update_progress(run_id, "parse", 1, 2, 0)

    row = db.get_run(run_id)
    assert row["status"] == "done"
    assert row["phase"] is None


# --- record_rebuild_exit ------------------------------------------------------------------------


def test_a_rebuild_that_dies_without_recording_fails_the_run_with_its_exit_code(db):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    db.set_rebuild(run_id, "running", pid=REBUILD_PID)

    record_rebuild_exit(db, run_id, 3)

    row = db.get_run(run_id)
    assert row["rebuild_status"] == "failed"
    assert "code 3" in row["error_message"]


def test_a_rebuild_that_recorded_its_outcome_is_left_alone(db):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    db.set_rebuild(run_id, "failed", "Embedding model failed to load")

    record_rebuild_exit(db, run_id, 1)

    assert db.get_run(run_id)["error_message"] == "Embedding model failed to load"


def test_a_clean_rebuild_exit_without_a_record_counts_as_done(db):
    run_id = _run(db)
    db.finish_run(run_id, _done(), rebuild_follows=True)

    record_rebuild_exit(db, run_id, 0)

    assert db.get_run(run_id)["rebuild_status"] == "done"


# --- Configuration ------------------------------------------------------------------------------


def test_the_progress_interval_comes_from_configuration(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("pipeline:\n  progress_interval_s: 0.5\n", encoding="utf-8")
    assert load_config(config).pipeline.progress_interval_s == 0.5

    config.write_text("pipeline:\n  name: x\n", encoding="utf-8")
    assert load_config(config).pipeline.progress_interval_s == 2.0

    config.write_text("pipeline:\n  progress_interval_s: -1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="progress_interval_s"):
        load_config(config)

    # NaN compares false with everything, so it would silently stop the throttled writes.
    config.write_text("pipeline:\n  progress_interval_s: .nan\n", encoding="utf-8")
    with pytest.raises(ValueError, match="progress_interval_s"):
        load_config(config)


# --- cli/rebuild_index.py --run-id ----------------------------------------------------------------


@pytest.fixture
def rebuild_env(tmp_path, monkeypatch, private_environ):
    """rebuild_index.main() over a real temporary database, with the embedding parts faked."""
    path = tmp_path / "filesystem.db"
    fake_settings = SimpleNamespace(
        embeddings=SimpleNamespace(
            model="test-model", index_dir=str(tmp_path / "index"), index_prefix="fsdocs"
        ),
        logging=None,
        storage=SimpleNamespace(database_path=str(path)),
    )
    monkeypatch.setattr("polder_agent_filesystem.config.load_config", lambda _path: fake_settings)
    monkeypatch.setattr("polder_agent_filesystem.logging_config.setup_logging", lambda _cfg: None)
    monkeypatch.setattr(
        "polder_agent_filesystem.rag.embedder.get_corpus_embedder",
        lambda _cfg: SimpleNamespace(dimension=8),
    )
    db = Database(path)
    db.initialize()
    run_id = db.start_run(PIPELINE_PID, pid_alive=NOBODY)
    db.finish_run(run_id, _done(), rebuild_follows=True)
    yield db, run_id
    db.close()


def _dirty_domain(db: Database, domain: str = "FINANCE") -> None:
    from polder_agent_filesystem.storage.models import ScannedFile

    sf = ScannedFile(
        root_key="docs",
        abspath="/srv/docs/a.txt",
        relpath="a.txt",
        extension="txt",
        size_bytes=10,
        mtime=1.0,
    )
    fid = db.insert_file(sf, "hash")
    db.update_after_parse(fid, "synthetic text", 1, 10, 1.0, "hash")
    db.update_after_classify(fid, ClassificationResult(domain=domain, confidence=0.9), 1)


def test_a_tracked_rebuild_with_nothing_to_do_finishes_the_run(rebuild_env):
    from polder_agent_filesystem.cli import rebuild_index

    db, run_id = rebuild_env

    rebuild_index.main(["--run-id", str(run_id)])

    row = db.get_run(run_id)
    assert row["rebuild_status"] == "done"
    assert row["pid"] == os.getpid()  # the rebuild took the row over while it ran


def test_a_tracked_rebuild_with_a_failed_shard_fails_the_run_but_exits_0(rebuild_env, monkeypatch):
    from polder_agent_filesystem.cli import rebuild_index

    db, run_id = rebuild_env
    _dirty_domain(db)

    def broken(*_a, **_kw):
        raise RuntimeError("synthetic shard failure")

    monkeypatch.setattr(rebuild_index, "_process_domain", broken)

    rebuild_index.main(["--run-id", str(run_id)])  # no SystemExit: exit code unchanged

    row = db.get_run(run_id)
    assert row["rebuild_status"] == "failed"
    assert row["error_message"] == "1 of 1 shards failed to rebuild."


def test_a_tracked_rebuild_with_a_failed_preflight_records_the_cause(rebuild_env, monkeypatch):
    from polder_agent_filesystem.cli import rebuild_index

    db, run_id = rebuild_env
    _dirty_domain(db)

    def refuse(_cfg):
        raise OSError("not in the local cache")

    monkeypatch.setattr("polder_agent_filesystem.rag.embedder.get_corpus_embedder", refuse)

    with pytest.raises(SystemExit) as stop:
        rebuild_index.main(["--run-id", str(run_id)])

    assert stop.value.code == 1
    row = db.get_run(run_id)
    assert row["rebuild_status"] == "failed"
    assert "test-model" in row["error_message"]


def test_an_untracked_rebuild_leaves_the_runs_alone(rebuild_env):
    from polder_agent_filesystem.cli import rebuild_index

    db, run_id = rebuild_env

    rebuild_index.main([])

    assert db.get_run(run_id)["rebuild_status"] == "pending"


# --- cli/run_pipeline.py ------------------------------------------------------------------------


@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    """run_pipeline.main() over an empty root: the run succeeds without classifying anything."""
    root = tmp_path / "docs"
    root.mkdir()
    s = Settings()
    s.sources = SourcesConfig(roots=[SourceRootConfig(key="docs", path=str(root))])
    s.storage.database_path = str(tmp_path / "filesystem.db")
    s.media = MediaConfig(dir=str(tmp_path / "media"))
    s.projects.dir = str(tmp_path / "projects")
    s.source_path = str(tmp_path / "config.yaml")
    monkeypatch.setattr("polder_agent_filesystem.config.load_config", lambda _path: s)
    monkeypatch.setattr("polder_agent_filesystem.logging_config.setup_logging", lambda _cfg: None)
    calls: list[list[str]] = []

    def fake_rebuild(_config_path, extra_args=None):
        calls.append(list(extra_args or []))
        return 0

    # Never a real subprocess; a test that wants another exit code patches it again.
    monkeypatch.setattr(
        "polder_agent_filesystem.pipeline.scheduler.run_rebuild_subprocess", fake_rebuild
    )
    return s, calls


def _last_run(path: str) -> dict:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1").fetchone())
    finally:
        conn.close()


def test_the_pipeline_passes_its_run_to_the_rebuild(pipeline_env):
    from polder_agent_filesystem.cli import run_pipeline

    s, calls = pipeline_env

    with pytest.raises(SystemExit) as stop:
        run_pipeline.main([])

    row = _last_run(s.storage.database_path)
    assert stop.value.code == 0
    assert calls == [["--run-id", str(row["id"])]]
    assert row["rebuild_status"] == "done"  # exit 0 without a record of its own


def test_a_rebuild_that_crashes_fails_the_run_with_its_exit_code(pipeline_env, monkeypatch):
    from polder_agent_filesystem.cli import run_pipeline

    s, _calls = pipeline_env
    monkeypatch.setattr(
        "polder_agent_filesystem.pipeline.scheduler.run_rebuild_subprocess",
        lambda _config, _extra=None: 9,
    )

    with pytest.raises(SystemExit) as stop:
        run_pipeline.main([])

    row = _last_run(s.storage.database_path)
    assert stop.value.code == 9
    assert row["status"] == "done"
    assert row["rebuild_status"] == "failed"
    assert "code 9" in row["error_message"]


def test_no_rebuild_means_finished_right_after_the_pipeline(pipeline_env):
    from polder_agent_filesystem.cli import run_pipeline

    s, calls = pipeline_env

    run_pipeline.main(["--no-rebuild"])

    row = _last_run(s.storage.database_path)
    assert row["status"] == "done"
    assert row["rebuild_status"] is None
    assert calls == []


def test_retry_failed_reaches_the_run(pipeline_env, monkeypatch):
    """--retry-failed parses unchanged failed files again (issue #244)."""
    from polder_agent_filesystem.cli import run_pipeline
    from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator

    seen: list[bool] = []
    real = PipelineOrchestrator.run

    def run(self, *args, **kwargs):
        seen.append(kwargs.get("retry_failed", False))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(PipelineOrchestrator, "run", run)

    run_pipeline.main(["--no-rebuild"])
    run_pipeline.main(["--no-rebuild", "--retry-failed"])

    assert seen == [False, True]


# --- Display-safe reasons (security review of #225) ---------------------------------------------


def test_a_failure_reason_leaves_out_the_file_name_of_an_os_error():
    exc = PermissionError(13, "Permission denied", "/srv/docs/HR/salaries 2026.xlsx")
    assert failure_detail(exc) == "PermissionError: Permission denied"
    assert failure_detail(RuntimeError("first line\nsecond line")) == "RuntimeError: first line"
    assert failure_detail(RuntimeError()) == "RuntimeError"


def test_a_stored_reason_has_no_url_credentials(db):
    run_id = db.start_run(os.getpid())
    db.finish_run(
        run_id,
        PipelineRunResult(
            status="failed",
            error_message="ValueError: refused http://user:s3cret@inference.example.test:8080/v1",
        ),
    )
    stored = db.get_run(run_id)["error_message"]
    assert "s3cret" not in stored
    assert stored == "ValueError: refused http://***@inference.example.test:8080/v1"
