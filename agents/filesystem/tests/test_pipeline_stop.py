"""A pipeline run that is stopped (the agent server shuts down) records what it did, in time.

rc.1 finding 1 and its review: a stop during the classify phase records the run as interrupted
and the changed files as pending before it waits for a classifier call under way; the scan and
the partition stop too; a run that ended just before the stop does not start its index rebuild
and says so; the pipeline command does not exit 0 for an interrupted run. Synthetic text files,
a fake classifier, no network.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from polder_agent_filesystem.config import (
    ClassifierConfig,
    DomainConfig,
    DomainsConfig,
    MediaConfig,
    ParserExtensionConfig,
    ParsersConfig,
    PotentialDomainsConfig,
    Settings,
    SourceRootConfig,
    SourcesConfig,
)
from polder_agent_filesystem.fetcher.filesystem_fetcher import ScanStopped, scan_root
from polder_agent_filesystem.pipeline import orchestrator as orchestrator_module
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.pipeline.progress import index_status
from polder_agent_filesystem.pipeline.scheduler import REBUILD_NOT_RUN_REASON, PipelineScheduler
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult, PipelineRunResult

#: Seconds a stop may take to be recorded: a poll of the stop event, a slow CI. Far below the
#: classifier call that the test holds open.
STOP_BOUND_S = 5.0


class _Classifier:
    """Answers at once, or (``hold``) blocks until the test releases it."""

    def __init__(self, hold: bool = False) -> None:
        self.hold = hold
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def classify_file(self, file_id, relpath, filename, full_text) -> ClassificationResult:
        self.calls += 1
        if self.hold:
            self.entered.set()
            assert self.release.wait(60), "the test never released the classifier"
        return ClassificationResult(
            domain="FINANCE", confidence=0.9, method="llm", input_hash=f"h{file_id}"
        )

    def classify_without_backend(self, *args: Any) -> ClassificationResult:
        raise AssertionError("the server was never down")

    def log_resolve_stats(self) -> dict[str, Any]:
        return {}


@pytest.fixture
def env(tmp_path: Path):
    root = tmp_path / "share"
    root.mkdir()
    settings = Settings()
    settings.sources = SourcesConfig(roots=[SourceRootConfig(key="share", path=str(root))])
    settings.parsers = ParsersConfig(
        extensions={"txt": ParserExtensionConfig(enabled=True)}, min_file_size_bytes=1
    )
    settings.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(key="FINANCE", name="Finance"),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    # One call at a time: the second file waits in the pool's queue while the first is held.
    settings.classifier = ClassifierConfig(keyword_pre_pass=False, max_concurrent_classify=1)
    settings.potential_domains = PotentialDomainsConfig(
        enabled=False, log_file=str(tmp_path / "pd.log")
    )
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    db = Database(tmp_path / "filesystem.db")
    db.initialize()
    yield settings, db, root
    db.close()


def _rows(db: Database) -> dict[str, dict[str, Any]]:
    rows = db._query("SELECT abspath, status, classification_version, error_message FROM files")
    return {Path(r["abspath"]).name: dict(r) for r in rows}


def _change(path: Path, text: str) -> None:
    """New content and a new mtime, so the partition sees the change."""
    before = path.stat().st_mtime
    path.write_text(text, encoding="utf-8")
    while path.stat().st_mtime == before:
        time.sleep(0.01)
        path.write_text(text, encoding="utf-8")


def test_a_stop_during_a_classifier_call_records_the_run_before_it_waits(env, monkeypatch):
    """Review M1: the stop is recorded while the call under way still runs, not after it."""
    monkeypatch.setattr(orchestrator_module, "CALL_GRACE_S", 60.0)
    settings, db, root = env
    (root / "a.txt").write_text("Synthetic invoice, first version.", encoding="utf-8")
    (root / "b.txt").write_text("Synthetic invoice, another one.", encoding="utf-8")
    first = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert first.status == "done"
    _change(root / "a.txt", "Synthetic invoice, second version.")
    _change(root / "b.txt", "Synthetic invoice, another one, changed.")

    held = _Classifier(hold=True)
    stop = threading.Event()
    outcome: dict[str, PipelineRunResult] = {}
    run = threading.Thread(
        target=lambda: outcome.setdefault(
            "result", PipelineOrchestrator(settings, db, classifier=held).run(stop=stop)
        )
    )
    run.start()
    try:
        assert held.entered.wait(60), "the classify phase never started"
        stop.set()
        deadline = time.monotonic() + STOP_BOUND_S
        while (db.get_last_run() or {}).get("status") != "interrupted":
            assert time.monotonic() < deadline, "the stop was not recorded while the call ran"
            time.sleep(0.05)
        assert run.is_alive(), "the classifier call under way was not waited for"
        last = db.get_last_run()
        assert last is not None
        assert last["phase"] is None
        assert last["rebuild_status"] is None
        # Both changed files: their new text is stored, and the next run classifies it.
        rows = _rows(db)
        assert {name: row["classification_version"] for name, row in rows.items()} == {
            "a.txt": None,
            "b.txt": None,
        }
    finally:
        held.release.set()
        run.join(30)
    assert not run.is_alive()
    assert outcome["result"].status == "interrupted"
    assert held.calls == 1, "a classifier call started after the stop"
    # The answer that came back after the stop is not stored either.
    assert all(row["classification_version"] is None for row in _rows(db).values())

    again = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert again.status == "done"
    assert again.files_resumed == 2
    assert all(row["classification_version"] is not None for row in _rows(db).values())


def test_a_classifier_call_that_does_not_end_is_left_after_the_grace(env, monkeypatch, caplog):
    monkeypatch.setattr(orchestrator_module, "CALL_GRACE_S", 0.2)
    settings, db, root = env
    (root / "a.txt").write_text("Synthetic invoice.", encoding="utf-8")
    held = _Classifier(hold=True)
    stop = threading.Event()
    threading.Thread(target=lambda: held.entered.wait(60) and stop.set(), daemon=True).start()
    try:
        started = time.monotonic()
        result = PipelineOrchestrator(settings, db, classifier=held).run(stop=stop)
        assert not held.release.is_set()
        assert time.monotonic() - started < 30  # the call goes on for 60 s
    finally:
        held.release.set()

    assert result.status == "interrupted"
    assert "1 classifier call(s) did not end" in caplog.text
    assert _rows(db)["a.txt"] == {
        "abspath": str(root / "a.txt"),
        "status": "active",
        "classification_version": None,
        "error_message": None,
    }
    again = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert (again.status, again.files_resumed, again.files_failed) == ("done", 1, 0)


def test_ctrl_c_ends_the_process_while_a_classifier_call_goes_on(tmp_path):
    """The interpreter waits at exit for the threads of a ThreadPoolExecutor, hence a process."""
    (tmp_path / "share").mkdir()
    (tmp_path / "share" / "a.txt").write_text("Synthetic invoice.", encoding="utf-8")
    script = textwrap.dedent("""
        import _thread, sys, threading, time
        from pathlib import Path
        from polder_agent_filesystem.config import (
            ParserExtensionConfig, ParsersConfig, Settings, SourceRootConfig, SourcesConfig,
        )
        from polder_agent_filesystem.pipeline import orchestrator
        from polder_agent_filesystem.storage.database import Database

        class Slow:
            def classify_file(self, *args):
                threading.Timer(0.2, _thread.interrupt_main).start()
                time.sleep(300)

        if __name__ == "__main__":
            orchestrator.CALL_GRACE_S = 0.2
            base = Path(sys.argv[1])
            settings = Settings()
            root = SourceRootConfig(key="share", path=str(base / "share"))
            settings.sources = SourcesConfig(roots=[root])
            settings.parsers = ParsersConfig(
                extensions={"txt": ParserExtensionConfig(enabled=True)}, min_file_size_bytes=1
            )
            db = Database(base / "filesystem.db")
            db.initialize()
            try:
                orchestrator.PipelineOrchestrator(settings, db, classifier=Slow()).run()
            except KeyboardInterrupt:
                print("interrupted")
            finally:
                db.close()
        """)
    program = tmp_path / "run_once.py"
    program.write_text(script, encoding="utf-8")

    done = subprocess.run(
        [sys.executable, str(program), str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=os.environ | {"PYTHONIOENCODING": "utf-8"},
    )

    assert done.stdout.strip() == "interrupted", done.stderr
    db = Database(tmp_path / "filesystem.db")
    db.initialize()
    try:
        row = _rows(db)["a.txt"]
    finally:
        db.close()
    assert (row["status"], row["classification_version"]) == ("active", None)


def test_a_stop_during_the_partition_hashes_no_further_file(env, monkeypatch):
    """Hashing changed files on a share takes time: the partition looks at the stop per file."""
    settings, db, root = env
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_text(f"Synthetic text of {name}.", encoding="utf-8")
    assert PipelineOrchestrator(settings, db, classifier=_Classifier()).run().status == "done"
    for name in ("a.txt", "b.txt"):
        _change(root / name, f"Synthetic text of {name}, changed.")
    (root / "c.txt").unlink()

    stop = threading.Event()
    hashed: list[str] = []
    real_hash = orchestrator_module.compute_file_hash

    def slow_hash(path: str) -> str:
        hashed.append(path)
        stop.set()  # the agent's stop arrives while this file is hashed
        return real_hash(path)

    monkeypatch.setattr(orchestrator_module, "compute_file_hash", slow_hash)
    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run(stop=stop)

    assert result.status == "interrupted"
    assert len(hashed) == 1
    last = db.get_last_run()
    assert last is not None
    assert (last["status"], last["phase"]) == ("interrupted", None)
    # The root's walk did not finish, so nothing of it was marked missing.
    assert _rows(db)["c.txt"]["status"] == "active"


def test_a_stop_ends_the_scan_without_a_partial_list(tmp_path):
    """A partial list would make the files not walked yet look deleted."""
    root = tmp_path / "share"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.txt").write_text("Synthetic.", encoding="utf-8")
    sources = SourcesConfig(roots=[SourceRootConfig(key="share", path=str(root))])
    stop = threading.Event()
    assert len(scan_root(sources.roots[0], sources, {"txt"}, stop=stop)) == 1
    stop.set()
    with pytest.raises(ScanStopped):
        scan_root(sources.roots[0], sources, {"txt"}, stop=stop)


# --- the scheduler: no index rebuild once the agent stops (review L3) --------------------------


class _DoneThenStopped:
    """A run that ends ``done`` with a rebuild to follow while the agent's stop arrives."""

    def __init__(self, db: Database, scheduler: PipelineScheduler, stop_in_thread: bool) -> None:
        self.db = db
        self.scheduler = scheduler
        self.stop_in_thread = stop_in_thread

    def run(
        self,
        rebuild_follows: bool = False,
        retry_failed: bool = False,
        stop: threading.Event | None = None,
    ):
        run_id = self.db.start_run(1)
        result = PipelineRunResult(status="done", run_id=run_id)
        self.db.finish_run(run_id, result, rebuild_follows=rebuild_follows)
        if self.stop_in_thread:
            self.scheduler.request_stop()
        return result


@pytest.mark.parametrize("stop_in_thread", [True, False])
def test_a_run_done_as_the_agent_stops_does_not_start_its_rebuild(
    tmp_path, monkeypatch, stop_in_thread
):
    db = Database(tmp_path / "filesystem.db")
    db.initialize()
    settings = Settings()
    settings.research.auto_rebuild_index_after_pipeline = True
    scheduler = PipelineScheduler(settings, db)
    rebuilds: list[int | None] = []

    async def rebuild(run_id: int | None = None) -> None:
        rebuilds.append(run_id)

    monkeypatch.setattr(scheduler, "_rebuild_index_in_subprocess", rebuild)
    monkeypatch.setattr(scheduler, "_orchestrator", _DoneThenStopped(db, scheduler, stop_in_thread))
    if not stop_in_thread:
        # The stop arrives after the run's thread decided, before the job goes on.
        real = scheduler._run_in_thread

        def then_stop(rebuild_follows: bool, retry_failed: bool = False):
            outcome = real(rebuild_follows, retry_failed)
            scheduler.request_stop()
            return outcome

        monkeypatch.setattr(scheduler, "_run_in_thread", then_stop)

    asyncio.run(scheduler.run_pipeline_job())

    assert rebuilds == []
    row = db.get_last_run()
    assert row is not None
    assert (row["status"], row["rebuild_status"], row["phase"]) == ("done", "interrupted", None)
    assert row["error_message"] == REBUILD_NOT_RUN_REASON
    run = index_status(db, settings, pid_alive=lambda _pid: True)["run"]
    # Not "running" for as long as the server's pid lives.
    assert (run["state"], run["error"]) == ("interrupted", REBUILD_NOT_RUN_REASON)
    db.close()


# --- the pipeline command (review L1) -----------------------------------------------------------


def test_the_pipeline_command_does_not_exit_0_for_an_interrupted_run(tmp_path, monkeypatch):
    from polder_agent_filesystem.cli import run_pipeline

    s = Settings()
    s.sources = SourcesConfig(roots=[])
    s.storage.database_path = str(tmp_path / "filesystem.db")
    s.source_path = str(tmp_path / "config.yaml")
    monkeypatch.setattr("polder_agent_filesystem.config.load_config", lambda _path: s)
    monkeypatch.setattr("polder_agent_filesystem.logging_config.setup_logging", lambda _cfg: None)
    rebuilds: list[Any] = []
    monkeypatch.setattr(
        "polder_agent_filesystem.pipeline.scheduler.run_rebuild_subprocess",
        lambda *args, **kwargs: rebuilds.append(args) or 0,
    )
    monkeypatch.setattr(
        PipelineOrchestrator,
        "run",
        lambda self, **kwargs: PipelineRunResult(status="interrupted", run_id=1),
    )

    with pytest.raises(SystemExit) as exit_:
        run_pipeline.main([])

    assert exit_.value.code == 1
    assert rebuilds == []


@pytest.mark.parametrize("retry_failed", [False, True])
def test_the_scheduler_passes_retry_failed_to_the_run(tmp_path, monkeypatch, retry_failed):
    """POST /v1/admin/run?retry_failed=true reaches the orchestrator (issue #402)."""
    db = Database(tmp_path / "filesystem.db")
    db.initialize()
    scheduler = PipelineScheduler(Settings(), db)
    seen: list[bool] = []

    class Recorder:
        def run(self, rebuild_follows=False, retry_failed=False, stop=None):
            seen.append(retry_failed)
            return PipelineRunResult(status="done")

    monkeypatch.setattr(scheduler, "_orchestrator", Recorder())

    async def no_rebuild(run_id: int | None = None) -> None:
        return None

    monkeypatch.setattr(scheduler, "_rebuild_index_in_subprocess", no_rebuild)

    asyncio.run(scheduler.run_pipeline_job(retry_failed=retry_failed))

    assert seen == [retry_failed]
