"""End-to-end orchestrator tests: real files + real parsers, mocked classifier."""

import re
import sqlite3
from pathlib import Path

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
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult


class StubClassifier:
    """Deterministic classifier standing in for DomainClassifier."""

    def __init__(self, domain="FINANCE"):
        self.domain = domain
        self.calls = 0

    def classify_file(self, file_id, relpath, filename, full_text):
        self.calls += 1
        return ClassificationResult(
            domain=self.domain, confidence=0.9, method="keyword", input_hash="stub"
        )

    def log_resolve_stats(self):
        """Part of the DomainClassifier interface the orchestrator calls."""
        return {}


def _make_docx(path: Path, text: str):
    import docx

    d = docx.Document()
    d.add_paragraph(text)
    d.save(str(path))


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "share"
    root.mkdir()
    _make_docx(root / "a.docx", "Document about invoice processing.")
    _make_docx(root / "b.docx", "Another invoice document.")

    settings = Settings()
    settings.sources = SourcesConfig(
        roots=[SourceRootConfig(key="share", path=str(root), enabled=True)],
        exclude_patterns=["~$*"],
    )
    settings.parsers = ParsersConfig(
        extensions={"docx": ParserExtensionConfig(enabled=True)},
        min_file_size_bytes=1,
    )
    settings.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(key="FINANCE", name="Finance", keywords=["invoice"]),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    settings.classifier = ClassifierConfig(max_concurrent_classify=2)
    settings.potential_domains = PotentialDomainsConfig(
        enabled=False, log_file=str(tmp_path / "pd.log")
    )
    settings.media = MediaConfig(dir=str(tmp_path / "mediastore"))

    db = Database(":memory:")
    db.initialize()
    yield settings, db, root
    db.close()


def test_first_run_processes_everything(env):
    settings, db, _root = env
    stub = StubClassifier()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.status == "done"
    assert result.files_new == 2
    assert result.files_skipped == 0
    assert stub.calls == 2
    assert "FINANCE" in result.domains_touched
    dirty = db.get_files_to_embed_for_domain("FINANCE", 1)
    assert len(dirty) == 2
    assert "invoice processing" in dirty[0]["full_text"] + dirty[1]["full_text"]


def test_second_run_skips_everything(env):
    settings, db, _root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.files_new == 0
    assert result.files_changed == 0
    assert result.files_skipped == 2
    assert stub.calls == 2  # no extra classification calls


def test_changed_file_reprocessed_and_archived(env):
    settings, db, root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()

    import time

    time.sleep(0.02)  # ensure a different mtime
    _make_docx(root / "a.docx", "Completely new content about invoices, version 2.")

    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.files_changed == 1
    assert result.files_skipped == 1

    # Look up by filename: on Windows the scanned abspath and resolve() can
    # differ in directory casing (case-insensitive FS reuses existing dirs).
    idx = db.get_files_index()
    fid = next(r["id"] for p, r in idx.items() if p.lower().endswith("a.docx"))
    assert "version 2" in db.get_full_text(fid)
    # previous generation archived -> rollback works
    assert db.rollback_file(fid) is True
    assert "version 2" not in db.get_full_text(fid)


def test_deleted_file_marked_missing(env):
    settings, db, root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    (root / "b.docx").unlink()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.files_missing == 1
    assert db.get_stats()["missing"] == 1


def test_classification_version_bump_reclassifies_without_reparse(env, monkeypatch):
    settings, db, _root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()

    import polder_agent_filesystem.pipeline.orchestrator as orch_mod

    # Simulate a bump relative to the real version, so this test keeps
    # working when CLASSIFICATION_VERSION advances in versioning.py.
    from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION

    bumped = CLASSIFICATION_VERSION + 1
    monkeypatch.setattr(orch_mod, "CLASSIFICATION_VERSION", bumped)
    monkeypatch.setattr(orch_mod, "needs_reclassify", lambda v: v is None or v < bumped)

    stub2 = StubClassifier(domain="GENERAL")
    result = PipelineOrchestrator(settings, db, classifier=stub2).run()
    assert result.files_resumed == 2
    assert stub2.calls == 2
    # domain moved FINANCE -> GENERAL: old shard flagged for rebuild
    assert "FINANCE" in db.get_domains_needing_embedding(1)


def test_dry_run_touches_nothing(env):
    settings, db, _root = env
    stub = StubClassifier()
    result = PipelineOrchestrator(settings, db, classifier=stub).run(dry_run=True)
    assert result.status == "dry-run"
    assert result.files_new == 2
    assert stub.calls == 0
    assert db.get_files_index() == {}


def test_dry_run_does_not_mark_missing_on_a_populated_db(env):
    """The empty-DB dry-run test above cannot catch this: partition() used to
    call mark_missing() unconditionally, 34 lines before the dry_run check, so
    a 'dry' run silently mutated the DB and a second dry-run then reported
    different counts than the first."""
    settings, db, root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    (root / "b.docx").unlink()

    before = {p: dict(r) for p, r in db.get_files_index().items()}
    result = PipelineOrchestrator(settings, db, classifier=stub).run(dry_run=True)

    assert result.files_missing == 1  # counted...
    assert db.get_stats()["missing"] == 0  # ...but NOT written
    assert {p: dict(r) for p, r in db.get_files_index().items()} == before

    # Two dry-runs in a row must report the same thing.
    again = PipelineOrchestrator(settings, db, classifier=stub).run(dry_run=True)
    assert again.files_missing == 1


def _row(db, filename: str) -> dict:
    """Look a row up by filename — abspath casing is not stable across
    os.path.abspath() and Path.resolve() on Windows, so exact-key lookup
    into get_files_index() is unreliable."""
    for path, r in db.get_files_index().items():
        if path.replace("\\", "/").lower().endswith("/" + filename.lower()):
            return r
    raise AssertionError(f"no row for {filename}")


def test_oversized_file_gets_its_own_status_not_missing(env):
    """An oversized file is present and healthy — we simply chose not to read
    it. It must stay queryable so the cap can be revisited later."""
    settings, db, root = env
    settings.sources.max_file_size_mb = 1
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 2

    # a.docx grows past the cap between runs.
    (root / "a.docx").write_bytes(b"x" * (2 * 1024 * 1024))
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert result.files_oversized == 1
    assert result.files_missing == 0, "oversized must not be reported as missing"
    assert db.get_stats()["missing"] == 0

    row = _row(db, "a.docx")
    assert row["status"] == "oversized"
    # Its stale text must be gone: it can no longer answer from old content,
    # and the shard that held it is flagged for rebuild.
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 1
    assert "FINANCE" in result.domains_touched


def test_oversized_file_that_shrinks_is_parsed_again(env):
    settings, db, root = env
    settings.sources.max_file_size_mb = 1
    stub = StubClassifier()
    (root / "b.docx").write_bytes(b"x" * (2 * 1024 * 1024))
    first = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert first.files_oversized == 1
    assert _row(db, "b.docx")["status"] == "oversized"

    _make_docx(root / "b.docx", "A normal invoice document again.")
    second = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert second.files_oversized == 0
    assert _row(db, "b.docx")["status"] == "active"


def test_parse_error_counts_as_failed(env):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    stub = StubClassifier()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.files_failed == 1
    assert result.files_new == 3  # partitioned as new, failed during parse
    assert stub.calls == 2  # broken file never reaches the classifier


# --- A dry-run over a read-only database ---------------------------------------


def test_dry_run_over_a_read_only_database_writes_nothing(env, tmp_path):
    """End to end: --dry-run opens the database read-only, so start_run /
    finish_run must not fire — a report that mutates what it reports on is not
    a report."""
    import hashlib

    settings, memory_db, _root = env
    memory_db.close()
    path = tmp_path / "filesystem.db"

    writable = Database(path)
    writable.initialize()
    PipelineOrchestrator(settings, writable, classifier=StubClassifier()).run()
    first_run = writable.get_last_run()
    writable.close()

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    read_only = Database(path)
    read_only.initialize(read_only=True)
    result = PipelineOrchestrator(settings, read_only, classifier=StubClassifier()).run(
        dry_run=True
    )

    assert result.status == "dry-run"
    assert result.files_skipped == 2
    assert read_only.get_last_run()["id"] == first_run["id"]  # no new run row
    read_only.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_a_scan_failure_during_a_dry_run_does_not_write_either(env, monkeypatch):
    """The failure path used to call finish_run() on a run_id that a dry-run
    never created."""
    settings, db, _root = env
    import polder_agent_filesystem.pipeline.orchestrator as orch_mod

    def _boom(*_a, **_kw):
        raise OSError("share unreachable")

    monkeypatch.setattr(orch_mod, "scan_all_roots", _boom)
    orchestrator = PipelineOrchestrator(settings, db, classifier=StubClassifier())

    result = orchestrator.run(dry_run=True)

    assert result.status == "failed"
    assert db.get_last_run() is None


def test_parallel_parse_produces_same_results(env):
    """max_concurrent_parse > 1 routes through ProcessPoolExecutor workers."""
    settings, db, root = env
    _make_docx(root / "c.docx", "Third invoice document for the pool.")
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    settings.parsers.max_concurrent_parse = 2
    stub = StubClassifier()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()
    assert result.status == "done"
    assert result.files_new == 4
    assert result.files_failed == 1
    assert stub.calls == 3
    dirty = db.get_files_to_embed_for_domain("FINANCE", 1)
    assert len(dirty) == 3


def _png_bytes(width: int = 128, height: int = 128, noisy: bool = True) -> bytes:
    """Noise PNG: incompressible, so it clears media.min_bytes. A flat fill of
    the same dimensions stays a few hundred bytes: the 'decoration' fixture."""
    import io
    import os

    from PIL import Image

    img = (
        Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
        if noisy
        else Image.new("RGB", (width, height), "white")
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_with_image(path: Path, text: str, images: list[bytes] | None = None) -> None:
    import io

    import docx

    d = docx.Document()
    d.add_paragraph(text)
    for blob in images if images is not None else [_png_bytes()]:
        d.add_picture(io.BytesIO(blob))
    d.save(str(path))


@pytest.mark.parametrize("concurrency", [1, 2])
def test_harvested_media_reaches_the_database(env, concurrency):
    """Workers write the bytes, the main process writes the rows: the split
    that lets parsing stay in a ProcessPoolExecutor without a second DB
    connection."""
    settings, db, root = env
    settings.parsers.max_concurrent_parse = concurrency
    _make_docx_with_image(root / "with-image.docx", "Invoice document with a screenshot.")

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert result.status == "done"

    row = _row(db, "with-image.docx")
    media = db.get_media_for_file(row["abspath"])
    assert len(media) == 1
    assert media[0]["file_name"] == "image1.png"
    assert media[0]["mime"] == "image/png"
    # The image marker sits in full_text; its label word is the parser's storage format.
    assert re.search(r"\[\w+: image1\.png\]", db.get_full_text(row["id"]))

    stored = [p for p in Path(settings.media.dir).rglob("*") if p.is_file()]
    assert len(stored) == 1
    assert stored[0].name == f"{media[0]['media_id']}.png"

    # Documents without images get no rows at all.
    assert db.get_media_for_file(_row(db, "a.docx")["abspath"]) == []


# --- Media counters over the worker boundary ------------------------------------


def test_media_counters_reach_the_run_result(env):
    """The parse phase runs in worker processes with no DB access, so the
    tally has to ride back on the worker result."""
    settings, db, root = env
    _make_docx_with_image(
        root / "a.docx", "Invoice manual.", [_png_bytes(), _png_bytes(noisy=False)]
    )

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.media.harvested == 1
    assert result.media.dropped == {"min_bytes": 1}
    assert result.media.summary_line().startswith("Media: 1 harvested")


def test_media_counters_survive_the_process_pool(env):
    """Same tally, but pickled back out of a real ProcessPoolExecutor."""
    settings, db, root = env
    settings.parsers.max_concurrent_parse = 2
    # Asymmetric on purpose: 2 + 1 can only add up if both worker results are
    # merged, where 1 + 1 could come from a single one counted twice.
    _make_docx_with_image(root / "a.docx", "Invoice manual.", [_png_bytes(), _png_bytes()])
    _make_docx_with_image(
        root / "b.docx", "Another invoice document.", [_png_bytes(), _png_bytes(noisy=False)]
    )

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.media.harvested == 3
    assert result.media.dropped == {"min_bytes": 1}


def test_the_run_logs_one_media_summary_line(env, caplog):
    settings, db, root = env
    _make_docx_with_image(root / "a.docx", "Invoice manual.", [_png_bytes()])

    with caplog.at_level("INFO", logger="filesystem.pipeline"):
        PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    media_lines = [r.message for r in caplog.records if r.message.startswith("Media: ")]
    assert media_lines == ["Media: 1 harvested, 0 OCR'd, 0 OCR cache hits, 0 dropped"]


def test_a_failed_parse_still_reports_what_its_harvest_did(env):
    """A document whose images all fall through the filters ends as a failure;
    its drops must not disappear with it."""
    settings, db, root = env
    (root / "a.docx").unlink()
    (root / "b.docx").unlink()
    _make_docx_with_image(root / "empty.docx", "", [_png_bytes(noisy=False)])

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.files_failed == 1
    assert result.media.dropped == {"min_bytes": 1}


def test_media_refs_follow_a_changed_document(env):
    settings, db, root = env
    f = root / "with-image.docx"
    _make_docx_with_image(f, "Invoice document with a screenshot.")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    abspath = _row(db, "with-image.docx")["abspath"]
    assert len(db.get_media_for_file(abspath)) == 1

    import time

    time.sleep(0.02)  # ensure a different mtime
    _make_docx(f, "Invoice document without a screenshot.")  # image removed

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert result.files_changed == 1
    assert db.get_media_for_file(abspath) == []


def test_init_worker_logging_routes_to_queue_and_quiets_pypdf():
    import logging
    import queue as queue_mod
    from logging.handlers import QueueHandler

    from polder_agent_filesystem.logging_config import init_worker_logging

    q = queue_mod.Queue()
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    old_pypdf = logging.getLogger("pypdf").level
    try:
        init_worker_logging(q, "INFO")
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0], QueueHandler)
        assert logging.getLogger("pypdf").level == logging.ERROR
        logging.getLogger("filesystem.parser").info("line from a worker")
        assert q.get_nowait().getMessage() == "line from a worker"
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
        logging.getLogger("pypdf").setLevel(old_pypdf)


def test_parallel_worker_log_records_reach_main_process(env):
    """A worker-side INFO record must arrive via the QueueListener."""
    import logging

    from openpyxl import Workbook

    from polder_agent_filesystem.config import ParserExtensionConfig

    settings, db, root = env
    settings.parsers.extensions["xlsx"] = ParserExtensionConfig(
        enabled=True, max_rows_per_sheet=100
    )
    settings.parsers.max_concurrent_parse = 2
    # Formula-only workbook: the worker's data_only=False fallback fires and
    # logs an INFO line: deterministic worker-side logging without OCR.
    wb = Workbook()
    wb.active["A1"] = "=1+1"
    wb.save(str(root / "formulas.xlsx"))

    records: list[logging.LogRecord] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    fs_logger = logging.getLogger("filesystem")
    grab = Grab()
    fs_logger.addHandler(grab)
    try:
        result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    finally:
        fs_logger.removeHandler(grab)

    assert result.status == "done"
    worker_msgs = [r.getMessage() for r in records if r.name == "filesystem.parser"]
    assert any("data_only=False" in m for m in worker_msgs), worker_msgs


# --- Run progress and failure handling (#225) ------------------------------------


class _BrokenClassifier(StubClassifier):
    def classify_file(self, file_id, relpath, filename, full_text):
        raise RuntimeError("classifier backend went away")


def test_progress_reaches_the_run_row_phase_by_phase(env, monkeypatch):
    settings, db, _root = env
    settings.pipeline.progress_interval_s = 0
    writes: list[tuple] = []
    real = db.update_progress

    def record(run_id, phase, files_done, files_total, files_failed):
        writes.append((phase, files_done, files_total, files_failed))
        real(run_id, phase, files_done, files_total, files_failed)

    monkeypatch.setattr(db, "update_progress", record)

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.run_id == db.get_last_run()["id"]
    assert [w[0] for w in writes] == ["parse", "parse", "parse", "classify", "classify", "classify"]
    assert writes[2] == ("parse", 2, 2, 0)
    assert writes[-1] == ("classify", 2, 2, 0)
    row = db.get_last_run()
    assert (row["status"], row["phase"], row["rebuild_status"]) == ("done", None, None)


def test_a_run_with_a_rebuild_to_follow_ends_pending(env):
    settings, db, _root = env

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run(
        rebuild_follows=True
    )

    row = db.get_run(result.run_id)
    assert (row["status"], row["rebuild_status"], row["phase"]) == ("done", "pending", "embed")


def test_a_classify_failure_ends_the_run_as_failed_and_is_raised(env):
    settings, db, _root = env

    with pytest.raises(RuntimeError, match="classifier backend went away"):
        PipelineOrchestrator(settings, db, classifier=_BrokenClassifier()).run(rebuild_follows=True)

    row = db.get_last_run()
    assert row["status"] == "failed"  # used to stay 'running' forever
    assert row["rebuild_status"] is None
    assert "classify" in row["error_message"]
    assert "RuntimeError" in row["error_message"]


def test_a_parse_phase_failure_ends_the_run_as_failed_and_is_raised(env, monkeypatch):
    settings, db, _root = env

    def broken(*_a, **_kw):
        raise sqlite3.OperationalError("disk I/O error\nsecond line stays out")

    monkeypatch.setattr(db, "update_after_parse", broken)

    with pytest.raises(sqlite3.OperationalError):
        PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    row = db.get_last_run()
    assert row["status"] == "failed"
    assert row["error_message"] == (
        "Indexing failed during the parse step: OperationalError: disk I/O error"
    )
