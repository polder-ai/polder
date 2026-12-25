"""End-to-end orchestrator tests: real files + real parsers, mocked classifier."""

import importlib.util
import os
import re
import sqlite3
import sys
import time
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
from polder_agent_filesystem.pipeline import orchestrator as orchestrator_module
from polder_agent_filesystem.pipeline import versioning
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


def test_a_changed_file_whose_classification_did_not_complete_is_classified_again(env):
    """Issue #400: a crash between parse and classify of a changed file must not leave the new
    content hash next to the old classification, or the next run skips the file and its new
    text keeps the old domain."""
    settings, db, root = env
    PipelineOrchestrator(settings, db, classifier=StubClassifier("FINANCE")).run()

    time.sleep(0.02)  # a different mtime
    _make_docx(root / "a.docx", "Now about employment contracts.")
    # The classifier raising stands in for the process dying after the parse was stored.
    with pytest.raises(RuntimeError):
        PipelineOrchestrator(settings, db, classifier=_BrokenClassifier()).run()

    after = StubClassifier("GENERAL")
    result = PipelineOrchestrator(settings, db, classifier=after).run()

    assert after.calls == 1  # the changed file only; the other one is unchanged
    assert result.files_skipped == 1
    idx = db.get_files_index()
    row = next(r for p, r in idx.items() if p.lower().endswith("a.docx"))
    assert row["domain"] == "GENERAL"
    assert row["classification_version"] == versioning.CLASSIFICATION_VERSION
    assert "employment contracts" in db.get_full_text(row["id"])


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


# --- Files in a format Polder does not read -------------------------------------------------------


def _load_builders():
    name = "legacy_office_builders"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


_builders = _load_builders()

_ENCRYPTED_FLAGS = 0x0300  # fEncrypted | fWhichTblStm in the FIB


def _enable_doc(settings) -> None:
    settings.parsers.extensions["doc"] = ParserExtensionConfig(enabled=True)


def _encrypted_doc(path: Path, text: str = "secret") -> None:
    _builders.build_doc(path, text, flags=_ENCRYPTED_FLAGS)


def _rtf_doc(path: Path) -> None:
    path.write_bytes(b"{\\rtf1\\ansi An invoice in RTF form}")


def _readable_doc(path: Path, text: str) -> None:
    _builders.build_doc(path, text)


def _summary_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "filesystem.pipeline" and "unsupported format" in r.getMessage()
    ]


class _ParseCalls:
    """Names of the files the parse processes parsed, read back from the fakes' log."""

    def __init__(self, fakes):
        self._fakes = fakes

    def _names(self) -> list[str]:
        return self._fakes.calls(self._fakes.log)

    def count(self, name: str) -> int:
        return self._names().count(name)

    def clear(self) -> None:
        self._fakes.log.unlink(missing_ok=True)

    def __eq__(self, other: object) -> bool:
        return self._names() == other

    def __repr__(self) -> str:
        return repr(self._names())


@pytest.fixture
def parse_calls(monkeypatch, parse_fakes):
    """Files handed to the parser; parsing runs in child processes, so they report to a file."""
    monkeypatch.setattr(orchestrator_module, "parse_worker", parse_fakes.recording_parse_worker)
    return _ParseCalls(parse_fakes)


def test_an_unsupported_file_gets_its_own_status_and_is_not_a_failure(env, caplog):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    stub = StubClassifier()

    with caplog.at_level("DEBUG", logger="filesystem.pipeline"):
        result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert (result.files_unsupported, result.files_failed) == (1, 0)
    assert result.unsupported_reasons == {"encrypted": 1}
    row = _row(db, "locked.doc")
    assert row["status"] == "unsupported"
    assert row["parser_version"] == versioning.parser_version_for("doc")
    assert row["content_hash"]
    assert stub.calls == 2, "an unsupported file has no text to classify"
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert db.get_stats()["errors"] == 0


def test_an_unchanged_unsupported_file_is_not_parsed_again(env, parse_calls):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    assert parse_calls.count("locked.doc") == 1
    parse_calls.clear()

    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert parse_calls == []
    assert (result.files_skipped, result.files_resumed, result.files_unsupported) == (3, 0, 0)
    assert stub.calls == 2
    assert _row(db, "locked.doc")["status"] == "unsupported"


def test_touching_an_unsupported_file_does_not_parse_it_or_make_it_active(env, parse_calls):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    stat = (root / "locked.doc").stat()
    os.utime(root / "locked.doc", (stat.st_atime, stat.st_mtime + 60))
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == []
    assert result.files_changed == 0
    assert _row(db, "locked.doc")["status"] == "unsupported"


def test_a_parser_version_bump_reads_an_unsupported_file_again(env, parse_calls, monkeypatch):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    bumped = versioning.parser_version_for("doc") + 1
    monkeypatch.setitem(versioning.PARSER_VERSIONS, "doc", bumped)
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == ["locked.doc"]
    assert result.files_resumed == 1
    row = _row(db, "locked.doc")
    assert (row["status"], row["parser_version"]) == ("unsupported", bumped)


def test_a_changed_unsupported_file_is_read_again_and_can_become_active(env, parse_calls):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    parse_calls.clear()

    _readable_doc(root / "locked.doc", "The invoice is readable now.\r")
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert parse_calls == ["locked.doc"]
    assert (result.files_changed, result.files_unsupported) == (1, 0)
    row = _row(db, "locked.doc")
    assert row["status"] == "active"
    assert "readable now" in db.get_full_text(row["id"])
    assert stub.calls == 3


def test_an_indexed_file_that_becomes_unsupported_leaves_its_shard(env):
    settings, db, root = env
    _enable_doc(settings)
    _readable_doc(root / "memo.doc", "An invoice memo.\r")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    for file in db.get_files_with_text_for_domain("FINANCE"):
        db.mark_embedded(file["id"], 1, file["text_hash"])
    assert db.get_domains_needing_embedding(1) == []
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 3

    _encrypted_doc(root / "memo.doc", "Now it is password-protected, and a bit longer.")
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert result.files_unsupported == 1
    row = _row(db, "memo.doc")
    assert (row["status"], db.get_full_text(row["id"])) == ("unsupported", None)
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 2
    assert "FINANCE" in result.domains_touched
    # The shard still holds its chunks: it must be rebuilt, from scratch.
    assert db.get_domains_needing_embedding(1) == ["FINANCE"]
    assert db.domain_needs_full_rebuild("FINANCE", 1) is True


def test_a_file_that_becomes_unsupported_keeps_no_old_text_and_no_images(env):
    settings, db, root = env
    _enable_doc(settings)
    stub = StubClassifier()
    _readable_doc(root / "memo.doc", "First version of the invoice memo.\r")
    PipelineOrchestrator(settings, db, classifier=stub).run()
    _readable_doc(root / "memo.doc", "Second version of the invoice memo, a bit longer.\r")
    PipelineOrchestrator(settings, db, classifier=stub).run()
    row = _row(db, "memo.doc")
    # What an earlier LibreOffice conversion would have left behind.
    db.upsert_media_for_file(
        row["abspath"],
        [{"media_id": "m" * 64, "ext": "png", "mime": "image/png", "byte_size": 9, "position": 0}],
    )
    versions = "SELECT COUNT(*) AS c FROM file_versions WHERE file_id = ?"
    assert db._query(versions, (row["id"],))[0]["c"] == 1
    assert len(db.get_media_for_file(row["abspath"])) == 1

    _encrypted_doc(root / "memo.doc", "Now it is password-protected, and a bit longer still.")
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert result.files_unsupported == 1
    assert _row(db, "memo.doc")["status"] == "unsupported"
    assert db._query(versions, (row["id"],))[0]["c"] == 0
    assert db.rollback_file(row["id"]) is False
    assert db.get_full_text(row["id"]) is None
    assert db.get_media_for_file(row["abspath"]) == []


def test_a_deleted_unsupported_file_is_reported_missing(env):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    (root / "locked.doc").unlink()
    dry = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run(dry_run=True)
    assert dry.files_missing == 1
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.files_missing == 1
    assert _row(db, "locked.doc")["status"] == "missing"


def test_one_summary_line_per_run_names_the_reasons(env, caplog):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked-1.doc")
    _encrypted_doc(root / "locked-2.doc", "another secret, a different size")
    _rtf_doc(root / "rich.doc")
    (root / "old.doc").write_bytes(b"\xdb\xa5" + b"\x00" * 100)

    with caplog.at_level("INFO", logger="filesystem.pipeline"):
        PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert _summary_lines(caplog) == [
        "4 files in an unsupported format could not be read (2 password-protected, "
        "1 RTF saved as .doc, 1 Word 95 and older). They are not tried again until they "
        "change. LibreOffice may read them (parsers.extensions.<ext>.method: libreoffice)."
    ]
    # Detail per file stays at DEBUG: no per-file line at INFO or above.
    assert not [r for r in caplog.records if "locked-1" in r.getMessage()]


def test_unchanged_unsupported_files_add_no_line_to_later_runs(env, caplog):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    with caplog.at_level("INFO", logger="filesystem.pipeline"):
        PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert _summary_lines(caplog) == []
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_the_unsupported_reason_survives_the_process_pool(env, caplog):
    """Workers return a tag, not the exception: the reason has to ride along."""
    settings, db, root = env
    _enable_doc(settings)
    settings.parsers.max_concurrent_parse = 2
    _encrypted_doc(root / "locked.doc")
    _rtf_doc(root / "rich.doc")

    with caplog.at_level("INFO", logger="filesystem.pipeline"):
        result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert result.unsupported_reasons == {"encrypted": 1, "rtf": 1}
    assert result.files_failed == 0
    assert [_row(db, n)["status"] for n in ("locked.doc", "rich.doc")] == ["unsupported"] * 2
    assert len(_summary_lines(caplog)) == 1


def test_the_partition_line_counts_unsupported_files(env):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert result.partition_line().endswith(", 1 unsupported")


def test_the_summary_omits_the_libreoffice_hint_when_every_file_is_encrypted():
    from polder_agent_filesystem.storage.models import PipelineRunResult

    result = PipelineRunResult(files_unsupported=1, unsupported_reasons={"encrypted": 1})
    assert result.unsupported_summary_line() == (
        "1 file in an unsupported format could not be read (1 password-protected). "
        "It is not tried again until it changes."
    )
    assert PipelineRunResult().unsupported_summary_line() == ""


# --- Hard parse limits and no retry of unchanged failed files (#244) ----------------------------


@pytest.fixture
def limit_worker(monkeypatch, parse_fakes):
    """Parse processes hang on files named hang*, allocate on huge*, and record every call."""
    monkeypatch.setattr(orchestrator_module, "parse_worker", parse_fakes.limit_testing_parse_worker)
    return _ParseCalls(parse_fakes)


def test_a_hanging_parse_is_stopped_and_the_other_files_are_indexed(env, limit_worker, caplog):
    settings, db, root = env
    settings.parsers.file_timeout_s = 5.0
    _make_docx(root / "hang-report.docx", "Never read: the parser hangs.")
    stub = StubClassifier()

    started = time.monotonic()
    with caplog.at_level("INFO"):
        result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert time.monotonic() - started < 30
    assert result.status == "done"
    assert (result.files_new, result.files_failed) == (3, 1)
    assert stub.calls == 2
    row = _row(db, "hang-report.docx")
    assert row["status"] == "error"
    assert row["error_message"] == (
        "parsing took longer than 5 s and was stopped (parsers.file_timeout_s)"
    )
    assert row["parser_version"] == versioning.parser_version_for("docx")
    assert {_row(db, n)["status"] for n in ("a.docx", "b.docx")} == {"active"}
    # The reason is logged at WARNING; the path only at DEBUG.
    stopped = [r for r in caplog.records if "Parse stopped" in r.getMessage()]
    assert stopped
    assert all(r.levelname == "WARNING" for r in stopped)
    assert not [r for r in caplog.records if "hang-report" in r.getMessage()]


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") or sys.platform in ("darwin", "win32")),
    reason="no memory cap on this operating system",
)
def test_a_parse_over_the_memory_cap_is_stopped(env, limit_worker):
    settings, db, root = env
    settings.parsers.file_memory_limit_mb = 256
    _make_docx(root / "huge-sheet.docx", "Never read: the parser allocates without bound.")

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert (result.status, result.files_failed) == ("done", 1)
    row = _row(db, "huge-sheet.docx")
    assert row["status"] == "error"
    # MemoryError (Linux, Windows) or the macOS watchdog; a C library may end the child instead.
    assert "parsers.file_memory_limit_mb" in row["error_message"]
    assert _row(db, "a.docx")["status"] == "active"


def test_an_unchanged_failed_file_is_not_parsed_again(env, parse_calls):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    assert parse_calls.count("broken.docx") == 1
    parse_calls.clear()

    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert parse_calls == []
    assert (result.files_skipped, result.files_resumed, result.files_failed) == (3, 0, 0)
    row = _row(db, "broken.docx")
    assert (row["status"], row["parser_version"]) == (
        "error",
        versioning.parser_version_for("docx"),
    )
    assert row["content_hash"]


def test_a_stopped_new_file_is_not_parsed_again_until_it_changes(env, limit_worker):
    settings, db, root = env
    settings.parsers.file_timeout_s = 5.0
    _make_docx(root / "hang-report.docx", "Never read: the parser hangs.")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    limit_worker.clear()

    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert limit_worker == []

    _make_docx(root / "hang-report.docx", "Changed, and much longer than it was before the change.")
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert limit_worker == ["hang-report.docx"]
    assert result.files_changed == 1


def test_touching_a_failed_file_does_not_parse_it_or_make_it_active(env, parse_calls):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    stat = (root / "broken.docx").stat()
    os.utime(root / "broken.docx", (stat.st_atime, stat.st_mtime + 60))
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == []
    assert result.files_changed == 0
    assert _row(db, "broken.docx")["status"] == "error"


def test_a_changed_failed_file_is_parsed_again_and_can_become_active(env, parse_calls):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    parse_calls.clear()

    _make_docx(root / "broken.docx", "Repaired: an invoice after all.")
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert parse_calls == ["broken.docx"]
    assert (result.files_changed, result.files_failed) == (1, 0)
    row = _row(db, "broken.docx")
    assert (row["status"], row["error_message"]) == ("active", None)


def test_a_parser_version_bump_parses_a_failed_file_again(env, parse_calls, monkeypatch):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    bumped = versioning.parser_version_for("docx") + 1
    monkeypatch.setitem(versioning.PARSER_VERSIONS, "docx", bumped)
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    # Every docx is parsed again; the failed one too, and it fails again with the new version.
    assert parse_calls.count("broken.docx") == 1
    row = _row(db, "broken.docx")
    assert (row["status"], row["parser_version"]) == ("error", bumped)


def test_retry_failed_parses_an_unchanged_failed_file_again(env, parse_calls):
    settings, db, root = env
    (root / "broken.docx").write_bytes(b"not a real docx file at all")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run(retry_failed=True)

    assert parse_calls == ["broken.docx"]
    assert (result.files_resumed, result.files_skipped, result.files_failed) == (1, 2, 1)
    assert _row(db, "broken.docx")["status"] == "error"


def test_an_indexed_file_that_changes_and_fails_leaves_its_shard_and_images(env):
    settings, db, root = env
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    for file in db.get_files_with_text_for_domain("FINANCE"):
        db.mark_embedded(file["id"], 1, file["text_hash"])
    row = _row(db, "a.docx")
    db.upsert_media_for_file(
        row["abspath"],
        [{"media_id": "m" * 64, "ext": "png", "mime": "image/png", "byte_size": 9, "position": 0}],
    )
    assert db.get_domains_needing_embedding(1) == []

    (root / "a.docx").write_bytes(b"damaged now: no longer a docx at all, and longer than before")
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert result.files_failed == 1
    row = _row(db, "a.docx")
    assert (row["status"], db.get_full_text(row["id"])) == ("error", None)
    assert db.get_media_for_file(row["abspath"]) == []
    assert "FINANCE" in result.domains_touched
    assert db.get_domains_needing_embedding(1) == ["FINANCE"]
    assert db.domain_needs_full_rebuild("FINANCE", 1) is True


def test_a_parser_bump_that_fails_keeps_the_old_text_for_rollback(env, parse_fakes, monkeypatch):
    """A failed re-parse of an unchanged file archives its text; rollback makes it searchable."""
    settings, db, _root = env
    monkeypatch.setattr(orchestrator_module, "parse_worker", parse_fakes.failing_parse_worker)
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    fid = _row(db, "a.docx")["id"]
    assert "invoice processing" in db.get_full_text(fid)

    monkeypatch.setitem(
        versioning.PARSER_VERSIONS, "docx", versioning.parser_version_for("docx") + 1
    )
    monkeypatch.setenv(parse_fakes.FAIL_ENV, "a.docx")  # the new parse processes see it
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert result.files_failed == 1
    row = _row(db, "a.docx")
    assert (row["status"], db.get_full_text(fid)) == ("error", None)
    assert fid not in {f["id"] for f in db.get_files_with_text_for_domain("FINANCE")}

    assert db.rollback_file(fid) is True

    row = _row(db, "a.docx")
    assert (row["status"], row["error_message"]) == ("active", None)
    assert "invoice processing" in db.get_full_text(fid)
    assert fid in {f["id"] for f in db.get_files_with_text_for_domain("FINANCE")}


# --- Switching the LibreOffice route re-reads .doc/.xls files (issue #356) ------------------------


class _Route:
    """What the orchestrator believes the way to read .doc/.xls is (the LibreOffice switch)."""

    def __init__(self, value: str = "builtin"):
        self.value = value

    def __call__(self, _parsers, _ext) -> str:
        return self.value


@pytest.fixture
def route(monkeypatch):
    fake = _Route()
    monkeypatch.setattr(orchestrator_module, "legacy_route", fake)
    return fake


def test_switching_libreoffice_on_reads_doc_files_again_but_not_others(env, parse_calls, route):
    settings, db, root = env
    _enable_doc(settings)
    _readable_doc(root / "memo.doc", "An invoice memo.\r")
    stub = StubClassifier()
    PipelineOrchestrator(settings, db, classifier=stub).run()
    parse_calls.clear()

    route.value = "libreoffice"
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    assert parse_calls == ["memo.doc"]
    assert result.files_resumed == 1
    assert _row(db, "memo.doc")["parser_version"] == versioning.parser_version_for("doc")
    assert db.get_state("legacy_route.doc") == "libreoffice"


def test_an_unchanged_route_reads_nothing_again(env, parse_calls, route):
    settings, db, root = env
    _enable_doc(settings)
    _readable_doc(root / "memo.doc", "An invoice memo.\r")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    route.value = "libreoffice"
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == []
    assert result.files_resumed == 0


def test_switching_libreoffice_off_reads_doc_files_again(env, parse_calls, route):
    settings, db, root = env
    _enable_doc(settings)
    _readable_doc(root / "memo.doc", "An invoice memo.\r")
    route.value = "libreoffice"
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    parse_calls.clear()

    route.value = "builtin"
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == ["memo.doc"]
    assert db.get_state("legacy_route.doc") == "builtin"


def test_switching_libreoffice_on_retries_a_file_the_builtin_reader_refused(
    env, parse_calls, route
):
    settings, db, root = env
    _enable_doc(settings)
    _encrypted_doc(root / "locked.doc")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    assert _row(db, "locked.doc")["status"] == "unsupported"
    parse_calls.clear()

    route.value = "libreoffice"
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()

    assert parse_calls == ["locked.doc"]


def test_a_dry_run_after_a_switch_counts_the_files_but_stores_nothing(env, route):
    settings, db, root = env
    _enable_doc(settings)
    _readable_doc(root / "memo.doc", "An invoice memo.\r")
    PipelineOrchestrator(settings, db, classifier=StubClassifier()).run()
    before = {p: dict(r) for p, r in db.get_files_index().items()}

    route.value = "libreoffice"
    result = PipelineOrchestrator(settings, db, classifier=StubClassifier()).run(dry_run=True)

    assert result.files_resumed == 1
    assert {p: dict(r) for p, r in db.get_files_index().items()} == before
    assert db.get_state("legacy_route.doc") == "builtin"
