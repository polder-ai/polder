"""A run while the classifier server is down: the files are classified again later (#260).

End to end through the real orchestrator, DomainClassifier and OpenAIBackend; only HTTP is
mocked (pytest-httpx). A callback plays the inference server, up or down per test step.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import tenacity
from pytest_httpx import HTTPXMock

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
        self.questions: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        question = json.loads(request.content)["messages"][1]["content"]
        self.questions.append(question)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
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
    time.sleep(0.02)  # a different mtime on coarse filesystems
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


def test_opening_an_index_from_older_code_reopens_its_failed_classifications(
    tmp_path: Path,
) -> None:
    """Older code stored a classifier error as final: fallback domain, confidence 0.0."""
    path = tmp_path / "filesystem.db"
    db = Database(path)
    db.initialize()
    failed = db.insert_file(_scanned("failed.txt"), "h1")
    fine = db.insert_file(_scanned("fine.txt"), "h2")
    db.update_after_parse(failed, "text", 2, 1, 1.0, "h1")
    db.update_after_parse(fine, "text", 2, 1, 1.0, "h2")
    old_error = ClassificationResult(
        domain="GENERAL", confidence=0.0, method="fallback", input_hash="cached-error"
    )
    db.update_after_classify(failed, old_error, CLASSIFICATION_VERSION)
    db.update_after_classify(
        fine,
        ClassificationResult(domain="LEGAL", confidence=0.9, input_hash="real"),
        CLASSIFICATION_VERSION,
    )
    db.close()

    reopened = Database(path)
    reopened.initialize()
    try:
        rows = _rows(reopened)
        assert rows["failed.txt"]["classification_version"] is None
        assert rows["failed.txt"]["classification_input_hash"] is None
        assert rows["failed.txt"]["domain"] == "GENERAL"  # stays searchable until then
        assert rows["fine.txt"]["classification_version"] == CLASSIFICATION_VERSION
        assert rows["fine.txt"]["classification_input_hash"] == "real"
    finally:
        reopened.close()
