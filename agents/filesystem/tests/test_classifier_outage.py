"""A run while the classifier server is down or busy: the files are classified again later.

An outage is #260, a server that answers 429 or 503 is #300.

End to end through the real orchestrator, DomainClassifier and OpenAIBackend; only HTTP is
mocked (pytest-httpx). A callback plays the inference server, up or down per test step.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import tenacity
from pytest_httpx import HTTPXMock

from polder_agent_filesystem.classifier import busy, domain_classifier
from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend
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
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult, ScannedFile

BASE = "http://127.0.0.1:8005"
CHAT = f"{BASE}/v1/chat/completions"


class FakeServer:
    """The inference server: refuses connections while down, otherwise answers by keyword."""

    def __init__(self) -> None:
        self.down = False
        self.busy: httpx.Response | None = None  # the answer to every question while set
        self.questions: list[str] = []
        # Called with each question before it is answered, on the requesting thread.
        self.before: Callable[[str], None] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        question = json.loads(request.content)["messages"][1]["content"]
        self.questions.append(question)
        if self.before is not None:
            self.before(question)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.busy is not None:
            return self.busy
        if "reset" in question:
            # The server dropped this one request: a failure on the file, not an outage.
            raise httpx.ReadError("connection reset by peer", request=request)
        if "broken" in question:
            return httpx.Response(500, text="model crashed")
        if "invoice" in question:
            answer = {"domain": "FINANCE", "confidence": 0.9}
        elif "vague" in question:
            # A real answer that lands on the fallback domain: below the confidence threshold.
            answer = {"domain": "FINANCE", "confidence": 0.2}
        else:
            answer = {"domain": "LEGAL", "confidence": 0.9}
        content = json.dumps({**answer, "suggested_new_domain": None, "rationale": "test"})
        return httpx.Response(
            200, json={"choices": [{"index": 0, "message": {"content": content}}]}
        )

    def files_asked(self) -> set[str]:
        """The distinct questions (one per file) the server received."""
        return set(self.questions)


@pytest.fixture
def server(httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    fake = FakeServer()
    httpx_mock.add_callback(fake, url=CHAT, is_reusable=True, is_optional=True)
    # The backend asks once which model is served; a 404 is the "no such route" case.
    httpx_mock.add_response(
        url=re.compile(rf"{re.escape(BASE)}/v1/models"),
        status_code=404,
        is_optional=True,
        is_reusable=True,
    )
    # No backoff between the backend's own retries, so a refused connection costs no time.
    monkeypatch.setattr(OpenAIBackend.classify.retry, "wait", tenacity.wait_none())
    return fake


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
            DomainConfig(key="FINANCE", name="Finance", path_hints=["\\finance\\"]),
            DomainConfig(key="LEGAL", name="Legal"),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    # One at a time, so "only the first file reached the server" is deterministic.
    settings.classifier = ClassifierConfig(
        backend="openai",
        model="test-model",
        openai_base_url=BASE,
        keyword_pre_pass=False,
        confidence_threshold=0.6,
        max_concurrent_classify=1,
    )
    settings.potential_domains = PotentialDomainsConfig(
        enabled=False, log_file=str(tmp_path / "pd.log")
    )
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    db = Database(tmp_path / "filesystem.db")
    db.initialize()
    yield settings, db, root
    db.close()


def _rows(db: Database) -> dict[str, dict[str, Any]]:
    """Classification columns per file name."""
    rows = db._query(
        "SELECT abspath, domain, prev_domain, classification_version, "
        "classification_input_hash, parsed_at, status FROM files"
    )
    return {Path(r["abspath"]).name: dict(r) for r in rows}


def _run(settings: Settings, db: Database):
    return PipelineOrchestrator(settings, db).run()


def test_files_classified_while_the_server_is_down_are_classified_again(
    env, server: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    settings, db, root = env
    (root / "march.txt").write_text("The invoice for March.", encoding="utf-8")
    (root / "terms.txt").write_text("General terms of the agreement.", encoding="utf-8")
    (root / "annex.txt").write_text("Annex to the agreement.", encoding="utf-8")

    server.down = True
    with caplog.at_level(logging.INFO):
        down = _run(settings, db)

    assert down.status == "done"
    assert down.files_failed == 0
    assert down.files_unclassified == 3
    assert "3 unclassified" in down.partition_line()
    # Only the first file reached the server; the rest of the run did not ask it again.
    assert len(server.files_asked()) == 1
    rows = _rows(db)
    for row in rows.values():
        assert row["domain"] == "GENERAL"  # searchable meanwhile, in the fallback shard
        assert row["classification_version"] is None
        assert row["classification_input_hash"] is None
    assert "GENERAL" in down.domains_touched
    summary = [r for r in caplog.records if "Classification degraded" in r.getMessage()]
    assert len(summary) == 1
    assert summary[0].levelno == logging.WARNING
    assert "3 files" in summary[0].getMessage()
    # The run-level lines name no file and quote no document.
    for record in caplog.records:
        message = record.getMessage()
        if "Classification degraded" in message or "not reachable" in message:
            assert ".txt" not in message
            assert "agreement" not in message

    parsed_at = {name: row["parsed_at"] for name, row in rows.items()}
    server.down = False
    server.questions.clear()
    back = _run(settings, db)

    assert back.files_resumed == 3
    assert back.files_unclassified == 0
    assert len(server.files_asked()) == 3
    rows = _rows(db)
    assert {name: row["domain"] for name, row in rows.items()} == {
        "march.txt": "FINANCE",
        "terms.txt": "LEGAL",
        "annex.txt": "LEGAL",
    }
    for name, row in rows.items():
        assert row["classification_version"] == CLASSIFICATION_VERSION
        assert row["classification_input_hash"]
        assert row["parsed_at"] == parsed_at[name]  # classified from the stored text
        assert row["prev_domain"] == "GENERAL"  # the fallback shard drops them on rebuild

    server.questions.clear()
    again = _run(settings, db)
    assert again.files_skipped == 3
    assert server.questions == []


def _no_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make the waits for a busy server take no time; returns the waits asked for."""
    waits: list[float] = []

    def wait_s(error: BaseException, attempt: int) -> float:
        waits.append(busy.busy_wait_s(error, attempt))
        return 0.0

    monkeypatch.setattr(domain_classifier, "busy_wait_s", wait_s)
    return waits


@pytest.mark.parametrize("status", [429, 503])
def test_a_server_that_stays_busy_leaves_the_files_for_the_next_run(
    env,
    server: FakeServer,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    settings, db, root = env
    settings.classifier.keyword_pre_pass = True
    settings.classifier.max_failed_classifications = 1  # one counted failure would be final
    waits = _no_wait(monkeypatch)
    (root / "a.txt").write_text("Annex to the agreement.", encoding="utf-8")
    (root / "b.txt").write_text("General terms of the agreement.", encoding="utf-8")
    (root / "finance").mkdir()
    (root / "finance" / "z.txt").write_text("Budget for next year.", encoding="utf-8")

    server.busy = httpx.Response(status, headers={"Retry-After": "7"}, text="busy")
    with caplog.at_level(logging.INFO):
        result = _run(settings, db)

    assert result.files_unclassified == 2
    # One file was sent, six times; after that the run used the keywords only.
    assert len(server.questions) == busy.MAX_BUSY_ATTEMPTS == 6
    assert len(server.files_asked()) == 1
    assert waits == [7.0] * 5
    rows = _rows(db)
    assert rows["z.txt"]["domain"] == "FINANCE"
    for name in ("a.txt", "b.txt"):
        assert rows[name]["domain"] == "GENERAL"
        assert rows[name]["classification_version"] is None
    attempts = db._query("SELECT DISTINCT classification_attempts AS n FROM files")
    assert [r["n"] for r in attempts] == [None]
    assert "too busy" in caplog.text

    server.busy = None
    back = _run(settings, db)
    assert back.files_unclassified == 0
    assert _rows(db)["a.txt"]["domain"] == "LEGAL"


def test_a_server_that_is_busy_for_a_moment_costs_no_file(
    env, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, db, root = env
    _no_wait(monkeypatch)
    (root / "a.txt").write_text("The agreement.", encoding="utf-8")
    server.busy = httpx.Response(429)

    def free_after_two(_question: str) -> None:
        if len(server.questions) == 3:
            server.busy = None

    server.before = free_after_two
    assert _run(settings, db).files_unclassified == 0
    assert len(server.questions) == 3
    assert _rows(db)["a.txt"]["domain"] == "LEGAL"


def test_a_stop_ends_the_wait_for_a_busy_server(env, server: FakeServer) -> None:
    settings, db, root = env
    (root / "a.txt").write_text("The agreement.", encoding="utf-8")
    server.busy = httpx.Response(429, headers={"Retry-After": "120"})
    stop = threading.Event()
    asked = threading.Event()
    server.before = lambda _question: asked.set()
    results: list[Any] = []
    run = threading.Thread(
        target=lambda: results.append(PipelineOrchestrator(settings, db).run(stop=stop)),
        daemon=True,
    )
    run.start()
    assert asked.wait(30)
    stop.set()
    run.join(30)  # far below the two minutes the server asked for

    assert not run.is_alive()
    assert results[0].status == "interrupted"
    assert len(server.questions) == 1
    assert _rows(db)["a.txt"]["classification_version"] is None


def test_ctrl_c_ends_the_wait_for_a_busy_server(
    env, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pipeline command runs without a stop event; Ctrl-C raises in its main thread."""
    settings, db, root = env
    (root / "contract.txt").write_text("A lease between two parties.", encoding="utf-8")
    server.busy = httpx.Response(503, headers={"Retry-After": "60"}, text="busy")
    asked = threading.Event()
    server.before = lambda _question: asked.set()

    def interrupted(*_args: Any, **_kwargs: Any) -> None:
        assert asked.wait(10)
        raise KeyboardInterrupt

    monkeypatch.setattr(orchestrator_module, "wait", interrupted)
    pipeline = PipelineOrchestrator(settings, db)
    raised: list[BaseException] = []

    def run() -> None:
        try:
            pipeline.run()
        except KeyboardInterrupt as e:
            raised.append(e)

    running = threading.Thread(target=run, daemon=True)
    running.start()
    running.join(10)
    ended = not running.is_alive()
    pipeline._get_classifier().stop.set()  # a run that hangs ends here, not after its waits
    running.join(10)

    assert ended
    assert len(raised) == 1


def test_a_deliberate_fallback_answer_is_final(env, server: FakeServer) -> None:
    settings, db, root = env
    (root / "notes.txt").write_text("Some vague notes.", encoding="utf-8")

    first = _run(settings, db)

    assert first.files_unclassified == 0
    row = _rows(db)["notes.txt"]
    assert row["domain"] == "GENERAL"
    assert row["classification_version"] == CLASSIFICATION_VERSION

    server.questions.clear()
    second = _run(settings, db)
    assert second.files_skipped == 1
    assert second.files_resumed == 0
    assert server.questions == []


def test_while_down_keywords_still_classify_and_a_changed_file_keeps_its_domain(
    env, server: FakeServer
) -> None:
    settings, db, root = env
    settings.classifier.keyword_pre_pass = True
    (root / "terms.txt").write_text("General terms of the agreement.", encoding="utf-8")
    _run(settings, db)
    assert _rows(db)["terms.txt"]["domain"] == "LEGAL"

    server.down = True
    server.questions.clear()
    # Longer than before: the size alone marks it changed, whatever the mtime resolution.
    (root / "terms.txt").write_text("General terms of the agreement, second edition.", "utf-8")
    (root / "finance").mkdir()
    (root / "finance" / "budget.txt").write_text("Budget for next year.", encoding="utf-8")
    (root / "memo.txt").write_text("A memo about the agreement.", encoding="utf-8")
    down = _run(settings, db)

    assert down.files_unclassified == 2
    assert len(server.files_asked()) == 1
    rows = _rows(db)
    # The keyword pre-pass needs no server.
    assert rows["budget.txt"]["domain"] == "FINANCE"
    assert rows["budget.txt"]["classification_version"] == CLASSIFICATION_VERSION
    # A changed file keeps the domain it had rather than moving to the fallback shard.
    assert rows["terms.txt"]["domain"] == "LEGAL"
    assert rows["terms.txt"]["classification_version"] is None
    assert rows["memo.txt"]["domain"] == "GENERAL"
    assert rows["memo.txt"]["classification_version"] is None

    server.down = False
    back = _run(settings, db)
    assert back.files_resumed == 2
    assert back.files_unclassified == 0
    rows = _rows(db)
    assert rows["terms.txt"]["domain"] == "LEGAL"
    assert rows["memo.txt"]["domain"] == "LEGAL"
    assert all(r["classification_version"] == CLASSIFICATION_VERSION for r in rows.values())


def test_a_failure_that_is_not_a_connection_error_does_not_stop_the_run(
    env, server: FakeServer
) -> None:
    settings, db, root = env
    (root / "a.txt").write_text("A broken document.", encoding="utf-8")
    (root / "b.txt").write_text("An invoice.", encoding="utf-8")
    (root / "c.txt").write_text("The agreement.", encoding="utf-8")

    result = _run(settings, db)

    assert result.files_unclassified == 1
    assert len(server.files_asked()) == 3  # the server answered, so every file was sent
    rows = _rows(db)
    assert rows["a.txt"]["classification_version"] is None
    assert rows["b.txt"]["domain"] == "FINANCE"
    assert rows["c.txt"]["domain"] == "LEGAL"

    server.questions.clear()
    retry = _run(settings, db)
    assert retry.files_resumed == 1
    assert len(server.files_asked()) == 1  # only the failed file is tried again


def _scanned(name: str) -> ScannedFile:
    return ScannedFile(
        root_key="share",
        abspath=f"/srv/share/{name}",
        relpath=name,
        extension="txt",
        size_bytes=1,
        mtime=1.0,
    )


def _as_written_by_older_code(path: Path) -> None:
    """Reset the data-migration marker, as in a database older code created."""
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA user_version = 0")
        con.commit()
    finally:
        con.close()


def _user_version(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()


def test_opening_an_index_from_older_code_reopens_its_failed_classifications(
    tmp_path: Path,
) -> None:
    """Older code stored a classifier error as final: fallback domain, confidence 0.0."""
    path = tmp_path / "filesystem.db"
    db = Database(path)
    db.initialize()
    failed = db.insert_file(_scanned("failed.txt"), "h1")
    fine = db.insert_file(_scanned("fine.txt"), "h2")
    newer = db.insert_file(_scanned("newer.txt"), "h3")
    for fid, h in ((failed, "h1"), (fine, "h2"), (newer, "h3")):
        db.update_after_parse(fid, "text", 2, 1, 1.0, h)
    old_error = ClassificationResult(
        domain="GENERAL", confidence=0.0, method="fallback", input_hash="cached-error"
    )
    db.update_after_classify(failed, old_error, CLASSIFICATION_VERSION)
    # The error result also went into the rollback history, under an older version.
    db.archive_generation(failed, keep=1)
    db.update_after_classify(
        fine,
        ClassificationResult(domain="LEGAL", confidence=0.9, input_hash="real"),
        CLASSIFICATION_VERSION,
    )
    # Written by NEWER code (a downgrade): not this code's to judge.
    db.update_after_classify(newer, old_error, CLASSIFICATION_VERSION + 1)
    db.close()
    _as_written_by_older_code(path)

    reopened = Database(path)
    reopened.initialize()
    try:
        rows = _rows(reopened)
        assert rows["failed.txt"]["classification_version"] is None
        assert rows["failed.txt"]["classification_input_hash"] is None
        assert rows["failed.txt"]["domain"] == "GENERAL"  # stays searchable until then
        assert rows["fine.txt"]["classification_version"] == CLASSIFICATION_VERSION
        assert rows["fine.txt"]["classification_input_hash"] == "real"
        assert rows["newer.txt"]["classification_version"] == CLASSIFICATION_VERSION + 1
        assert rows["newer.txt"]["classification_input_hash"] == "cached-error"
        archived = reopened._query(
            "SELECT classification_version FROM file_versions WHERE file_id = ?", (failed,)
        )
        assert [r["classification_version"] for r in archived] == [None]
        # A rollback restores it as still to be classified, not as a final fallback.
        assert reopened.rollback_file(failed) is True
        restored = _rows(reopened)["failed.txt"]
        assert restored["classification_version"] is None
        assert restored["classification_input_hash"] is None
    finally:
        reopened.close()


def test_the_migration_runs_once_per_database(tmp_path: Path) -> None:
    """Its scan reads every row, full text included: not on every open."""
    path = tmp_path / "filesystem.db"
    db = Database(path)
    db.initialize()
    db.close()
    assert _user_version(path) >= 1

    db = Database(path)
    db.initialize()
    fid = db.insert_file(_scanned("given-up.txt"), "h1")
    db.update_after_parse(fid, "text", 2, 1, 1.0, "h1")
    # What this code stores on purpose for a file the classifier keeps failing on.
    db.update_after_classify(
        fid,
        ClassificationResult(domain="GENERAL", confidence=0.0, method="fallback"),
        CLASSIFICATION_VERSION,
    )
    db.close()

    reopened = Database(path)
    reopened.initialize()
    try:
        assert _rows(reopened)["given-up.txt"]["classification_version"] == (CLASSIFICATION_VERSION)
    finally:
        reopened.close()


def test_an_outage_during_a_content_change_keeps_the_rollback_history(
    env, server: FakeServer
) -> None:
    settings, db, root = env
    assert settings.storage.keep_previous_generations == 1
    (root / "terms.txt").write_text("Terms, first edition.", encoding="utf-8")
    _run(settings, db)

    server.down = True
    (root / "terms.txt").write_text("Terms, second edition, rewritten.", encoding="utf-8")
    _run(settings, db)

    server.down = False
    back = _run(settings, db)
    assert back.files_resumed == 1

    archived = db._query("SELECT full_text, classification_version FROM file_versions")
    assert [(r["full_text"], r["classification_version"]) for r in archived] == [
        ("Terms, first edition.", CLASSIFICATION_VERSION)
    ]
    fid = db._query("SELECT id FROM files")[0]["id"]
    assert db.rollback_file(fid) is True
    assert db.get_full_text(fid) == "Terms, first edition."
    restored = _rows(db)["terms.txt"]
    assert restored["classification_version"] == CLASSIFICATION_VERSION
    # The cache key belonged to the second edition; it must not vouch for the first.
    assert restored["classification_input_hash"] is None


def test_a_file_the_server_keeps_failing_on_is_given_up_after_the_configured_runs(
    env, server: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    settings, db, root = env
    settings.classifier.max_failed_classifications = 3
    (root / "a.txt").write_text("A broken document.", encoding="utf-8")

    def run_pending() -> None:
        assert _run(settings, db).files_unclassified == 1
        assert _rows(db)["a.txt"]["classification_version"] is None

    run_pending()
    run_pending()
    # New content, new attempts: the two failures above no longer count.
    (root / "a.txt").write_text("A broken document, now a bit longer.", encoding="utf-8")
    run_pending()
    # An unreachable server says nothing about the file: it does not count either.
    server.down = True
    run_pending()
    server.down = False
    run_pending()

    with caplog.at_level(logging.WARNING):
        given_up_run = _run(settings, db)

    assert given_up_run.files_unclassified == 0
    row = _rows(db)["a.txt"]
    assert row["domain"] == "GENERAL"
    assert row["classification_version"] == CLASSIFICATION_VERSION
    assert row["classification_input_hash"] is None  # never a cache entry
    given_up = [r for r in caplog.records if "given up" in r.getMessage()]
    assert len(given_up) == 1
    assert "a.txt" not in given_up[0].getMessage()

    server.questions.clear()
    assert _run(settings, db).files_skipped == 1
    assert server.questions == []


def test_a_connection_reset_fails_one_file_and_the_run_goes_on(env, server: FakeServer) -> None:
    settings, db, root = env
    (root / "a.txt").write_text("A reset document.", encoding="utf-8")
    (root / "b.txt").write_text("An invoice.", encoding="utf-8")
    (root / "c.txt").write_text("The agreement.", encoding="utf-8")

    result = _run(settings, db)

    assert result.files_unclassified == 1
    assert len(server.files_asked()) == 3  # the reset did not stop the run
    rows = _rows(db)
    assert rows["a.txt"]["classification_version"] is None
    assert rows["b.txt"]["domain"] == "FINANCE"
    assert rows["c.txt"]["domain"] == "LEGAL"


def test_an_outage_with_several_files_in_flight_counts_every_file_once(
    env, server: FakeServer
) -> None:
    """Three requests are in flight together when the server goes down."""
    settings, db, root = env
    settings.classifier.max_concurrent_classify = 3
    settings.classifier.keyword_pre_pass = True
    for n in range(6):
        (root / f"doc{n}.txt").write_text(f"Agreement number {n}.", encoding="utf-8")
    (root / "finance").mkdir()
    for n in range(2):
        (root / "finance" / f"budget{n}.txt").write_text(f"Budget {n}.", encoding="utf-8")

    # The server holds the first three requests until all three have arrived, then goes down
    # under them; the backend's own retries of those requests find it down too.
    in_flight = threading.Barrier(3, timeout=10)
    first_seen: set[str] = set()
    lock = threading.Lock()

    def going_down(question: str) -> None:
        with lock:
            arriving = question not in first_seen
            first_seen.add(question)
        if arriving:
            # A fourth file would wait here until the timeout and fail the test.
            in_flight.wait()
        server.down = True

    server.before = going_down

    down = _run(settings, db)

    assert down.status == "done"
    assert down.files_failed == 0
    assert len(server.files_asked()) == 3  # only the three in flight reached the server
    assert down.files_unclassified == 6
    rows = _rows(db)
    budgets = [r for name, r in rows.items() if name.startswith("budget")]
    assert [r["domain"] for r in budgets] == ["FINANCE", "FINANCE"]
    pending = [r for r in rows.values() if r["classification_version"] is None]
    assert len(pending) == 6

    server.before = None
    server.down = False
    server.questions.clear()
    back = _run(settings, db)
    assert back.files_resumed == 6
    assert back.files_unclassified == 0
    assert len(server.files_asked()) == 6
    assert all(r["classification_version"] == CLASSIFICATION_VERSION for r in _rows(db).values())
