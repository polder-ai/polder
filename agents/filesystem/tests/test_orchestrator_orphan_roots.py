"""Rows under a root key that is no longer configured (#273).

``mark_missing`` only looks at the keys it scans. A root removed from the configuration, or a key
renamed by hand, left its rows under a key no scan ever looked at again: a removed root's
documents stayed active, and after a rename a file deleted later kept answering questions. These
tests cover removal, rename, and the roots that must keep their rows (unreachable, disabled).

Real files and the real text parser; the classifier is a stub.
"""

import os
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    ClassifierConfig,
    DomainConfig,
    DomainsConfig,
    EmbeddingsConfig,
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
from polder_agent_filesystem.storage.models import ClassificationResult, PipelineRunResult


class StubClassifier:
    """Deterministic classifier: files whose name starts with "b" are GENERAL, the rest FINANCE."""

    def classify_file(self, file_id, relpath, filename, full_text):
        domain = "GENERAL" if filename.startswith("b") else "FINANCE"
        return ClassificationResult(
            domain=domain, confidence=0.9, method="keyword", input_hash="stub"
        )

    def log_resolve_stats(self):
        """Part of the DomainClassifier interface the orchestrator calls."""
        return {}


@pytest.fixture
def env(tmp_path):
    """Root "documents" (two FINANCE files) and root "share" (one GENERAL file)."""
    folder_a = tmp_path / "folder_a"
    folder_b = tmp_path / "folder_b"
    for d in (folder_a, folder_b):
        d.mkdir()
    (folder_a / "a1.txt").write_text("Invoice about the kiwi harvest.\n", encoding="utf-8")
    (folder_a / "a2.txt").write_text("Invoice about mango transport.\n", encoding="utf-8")
    (folder_b / "b1.txt").write_text("General note about the office plants.\n", encoding="utf-8")

    settings = Settings()
    settings.sources = SourcesConfig(
        roots=[
            SourceRootConfig(key="documents", path=str(folder_a), enabled=True),
            SourceRootConfig(key="share", path=str(folder_b), enabled=True),
        ],
        exclude_patterns=["~$*"],
    )
    settings.parsers = ParsersConfig(
        extensions={"txt": ParserExtensionConfig(enabled=True)},
        min_file_size_bytes=1,
        max_concurrent_parse=1,
    )
    settings.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(key="FINANCE", name="Finance", keywords=["invoice"]),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    settings.classifier = ClassifierConfig(max_concurrent_classify=1)
    settings.potential_domains = PotentialDomainsConfig(
        enabled=False, log_file=str(tmp_path / "pd.log")
    )
    settings.media = MediaConfig(dir=str(tmp_path / "mediastore"))
    settings.embeddings = EmbeddingsConfig(
        index_dir=str(tmp_path / "index"), chunk_max_chars=400, chunk_overlap_chars=0, batch_size=8
    )

    db = Database(":memory:")
    db.initialize()
    yield settings, db, folder_a, folder_b
    db.close()


def _run(settings, db, dry_run: bool = False) -> PipelineRunResult:
    """Run the pipeline once with the stub classifier."""
    return PipelineOrchestrator(settings, db, classifier=StubClassifier()).run(dry_run=dry_run)


def _row(db, filename: str) -> dict:
    """Look a row up by filename: abspath casing is not stable on Windows."""
    for path, r in db.get_files_index().items():
        if path.replace("\\", "/").lower().endswith("/" + filename.lower()):
            return r
    raise AssertionError(f"no row for {filename}")


def _statuses(db) -> dict[str, str]:
    """Return ``{filename: status}`` for every row."""
    return {Path(p).name: r["status"] for p, r in db.get_files_index().items()}


def test_removed_root_documents_become_missing(env):
    settings, db, _folder_a, _folder_b = env
    _run(settings, db)
    assert len(db.get_files_with_text_for_domain("GENERAL")) == 1

    settings.sources.roots = [r for r in settings.sources.roots if r.key != "share"]
    result = _run(settings, db)

    assert _statuses(db) == {"a1.txt": "active", "a2.txt": "active", "b1.txt": "missing"}
    assert result.files_missing == 1
    assert "GENERAL" in result.domains_touched
    assert db.get_files_with_text_for_domain("GENERAL") == []

    # Nothing left to sweep on the next run.
    again = _run(settings, db)
    assert (again.files_missing, again.domains_touched) == (0, [])


def test_renamed_key_moves_present_files_and_misses_deleted_ones(env):
    settings, db, folder_a, _folder_b = env
    _run(settings, db)

    settings.sources.roots[0].key = "papers"
    renamed = _run(settings, db)

    assert _row(db, "a1.txt")["root_key"] == "papers"
    assert _row(db, "a2.txt")["root_key"] == "papers"
    assert _statuses(db) == {"a1.txt": "active", "a2.txt": "active", "b1.txt": "active"}
    assert (renamed.files_new, renamed.files_skipped, renamed.files_missing) == (0, 3, 0)

    (folder_a / "a1.txt").unlink()
    gone = _run(settings, db)

    assert _row(db, "a1.txt")["status"] == "missing"
    assert gone.files_missing == 1
    assert gone.domains_touched == ["FINANCE"]
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 1


def test_renamed_key_with_a_file_deleted_in_the_same_step(env):
    """Key renamed and a file deleted before the next run: the sweep catches the deleted one."""
    settings, db, folder_a, _folder_b = env
    _run(settings, db)

    settings.sources.roots[0].key = "papers"
    (folder_a / "a2.txt").unlink()
    result = _run(settings, db)

    assert _row(db, "a1.txt")["root_key"] == "papers"
    assert _statuses(db) == {"a1.txt": "active", "a2.txt": "missing", "b1.txt": "active"}
    assert result.files_missing == 1
    assert result.domains_touched == ["FINANCE"]


def test_removed_root_inside_a_remaining_root_moves_its_files(env, tmp_path):
    """A removed root's files that a remaining root also contains stay searchable, under it."""
    settings, db, _folder_a, _folder_b = env
    _run(settings, db)

    settings.sources.roots = [SourceRootConfig(key="all", path=str(tmp_path), enabled=True)]
    result = _run(settings, db)

    assert set(_statuses(db).values()) == {"active"}
    assert {r["root_key"] for r in db.get_files_index().values()} == {"all"}
    assert result.files_missing == 0


def test_dry_run_counts_orphans_but_writes_nothing(env):
    settings, db, _folder_a, _folder_b = env
    _run(settings, db)
    settings.sources.roots = [r for r in settings.sources.roots if r.key != "share"]

    snapshot = db.get_files_index()
    result = _run(settings, db, dry_run=True)

    assert result.status == "dry-run"
    assert result.files_missing == 1
    assert "GENERAL" in result.domains_touched
    assert db.get_files_index() == snapshot


def test_unreachable_configured_root_keeps_its_documents(env, tmp_path):
    """A share that is down fails the scan before anything is marked, also with a removed root
    in the same configuration change. Regression guard: unchanged behavior."""
    settings, db, _folder_a, folder_b = env
    _run(settings, db)

    os.replace(folder_b, tmp_path / "unplugged")
    settings.sources.roots = [r for r in settings.sources.roots if r.key != "documents"]
    result = _run(settings, db)

    assert result.status == "failed"
    assert set(_statuses(db).values()) == {"active"}


def test_disabled_root_keeps_its_documents(env):
    """A disabled root is still configured: it is not scanned, and the sweep leaves its rows."""
    settings, db, _folder_a, _folder_b = env
    _run(settings, db)

    settings.sources.roots[1].enabled = False
    result = _run(settings, db)

    assert set(_statuses(db).values()) == {"active"}
    assert result.files_missing == 0


def test_no_roots_configured_leaves_documents_alone(env):
    """An empty root list is a broken configuration, not a request to drop everything."""
    settings, db, _folder_a, _folder_b = env
    _run(settings, db)

    settings.sources.roots = []
    result = _run(settings, db)

    assert set(_statuses(db).values()) == {"active"}
    assert result.files_missing == 0
