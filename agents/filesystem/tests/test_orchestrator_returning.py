"""Files that come back after a run in which they were missing (#259).

A row marked ``missing`` whose file shows up again with the same size and mtime used to take the
unchanged fast path in ``partition()`` and stay ``missing`` forever: invisible to search, and its
domain never rebuilt. These tests cover the ways a file comes back (documents folder switched back,
file moved out and back, text purged while it was away) and what the shard sees afterwards, with
and without an index rebuild in between.

Real files and the real text parser; the classifier and the embedder are stubs.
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
from polder_agent_filesystem.rag.versioning import EMBEDDING_VERSION
from polder_agent_filesystem.storage.database import Database, compute_text_hash
from polder_agent_filesystem.storage.models import ClassificationResult, PipelineRunResult


class StubClassifier:
    """Deterministic classifier: files whose name starts with "b" are GENERAL, the rest FINANCE."""

    def __init__(self):
        self.calls = 0

    def classify_file(self, file_id, relpath, filename, full_text):
        self.calls += 1
        domain = "GENERAL" if filename.startswith("b") else "FINANCE"
        return ClassificationResult(
            domain=domain, confidence=0.9, method="keyword", input_hash="stub"
        )

    def log_resolve_stats(self):
        """Part of the DomainClassifier interface the orchestrator calls."""
        return {}


@pytest.fixture
def env(tmp_path):
    """Folder A (two FINANCE files), folder B (one GENERAL file), and a place outside both."""
    folder_a = tmp_path / "folder_a"
    folder_b = tmp_path / "folder_b"
    away = tmp_path / "away"
    for d in (folder_a, folder_b, away):
        d.mkdir()
    (folder_a / "a1.txt").write_text("Invoice about the kiwi harvest.\n", encoding="utf-8")
    (folder_a / "a2.txt").write_text("Invoice about mango transport.\n", encoding="utf-8")
    (folder_b / "b1.txt").write_text("General note about the office plants.\n", encoding="utf-8")

    settings = Settings()
    settings.sources = SourcesConfig(
        roots=[SourceRootConfig(key="documents", path=str(folder_a), enabled=True)],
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
    yield settings, db, folder_a, folder_b, away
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


def _embedding_state(db, filename: str) -> tuple:
    """Return the file's ``(embedding_version, embedded_text_hash)``."""
    rows = db._query(
        "SELECT embedding_version, embedded_text_hash FROM files WHERE id = ?",
        (_row(db, filename)["id"],),
    )
    return rows[0]["embedding_version"], rows[0]["embedded_text_hash"]


def _simulate_rebuild(db, domain: str) -> None:
    """The database side of a full shard rebuild (cli/rebuild_index.py ``_rebuild``)."""
    for f in db.get_files_with_text_for_domain(domain):
        db.mark_embedded(f["id"], EMBEDDING_VERSION, compute_text_hash(f["full_text"]))
    db.finalize_domain_rebuild(domain)


def _move_out(folder: Path, away: Path, name: str) -> os.stat_result:
    """Move a file out of the folder and return its stat from before the move."""
    before = (folder / name).stat()
    os.replace(folder / name, away / name)
    return before


def _move_back(folder: Path, away: Path, name: str, before: os.stat_result) -> None:
    """Move a file back into the folder; size and mtime must be unchanged."""
    os.replace(away / name, folder / name)
    after = (folder / name).stat()
    # The point of the bug: nothing the fast path looks at has changed.
    assert (after.st_size, after.st_mtime) == (before.st_size, before.st_mtime)


def test_folder_switched_back_restores_its_files(env):
    settings, db, folder_a, folder_b, _away = env
    assert _run(settings, db).files_new == 2

    settings.sources.roots[0].path = str(folder_b)
    switched = _run(settings, db)
    assert (switched.files_new, switched.files_missing) == (1, 2)
    assert _row(db, "a1.txt")["status"] == "missing"

    settings.sources.roots[0].path = str(folder_a)
    back = _run(settings, db)

    assert _row(db, "a1.txt")["status"] == "active"
    assert _row(db, "a2.txt")["status"] == "active"
    assert _row(db, "b1.txt")["status"] == "missing"
    assert back.files_restored == 2
    assert (back.files_new, back.files_changed, back.files_skipped) == (0, 0, 0)
    assert back.files_missing == 1
    assert "FINANCE" in back.domains_touched
    assert "2 restored" in back.partition_line()
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 2


def test_file_moved_out_and_back_is_active_again(env):
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)

    before = _move_out(folder_a, away, "a1.txt")
    assert _run(settings, db).files_missing == 1
    _move_back(folder_a, away, "a1.txt", before)

    result = _run(settings, db)

    assert _row(db, "a1.txt")["status"] == "active"
    assert (result.files_restored, result.files_skipped, result.files_missing) == (1, 1, 0)
    assert result.domains_touched == ["FINANCE"]
    assert db.get_stats()["missing"] == 0


def test_rebuild_while_missing_puts_the_returning_file_back_in_the_shard(env):
    """A rebuild while the file was away dropped its chunks and reset its embedding columns, so
    once it is active again the planner must see its domain as dirty and append it."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    _simulate_rebuild(db, "FINANCE")
    assert db.get_domains_needing_embedding(EMBEDDING_VERSION) == []

    before = _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    assert db.domain_needs_full_rebuild("FINANCE", EMBEDDING_VERSION) is True
    _simulate_rebuild(db, "FINANCE")
    assert _embedding_state(db, "a1.txt") == (None, None)
    assert db.get_domains_needing_embedding(EMBEDDING_VERSION) == []

    _move_back(folder_a, away, "a1.txt", before)
    result = _run(settings, db)

    assert db.get_domains_needing_embedding(EMBEDDING_VERSION) == ["FINANCE"]
    assert result.files_restored == 1
    to_embed = db.get_files_to_embed_for_domain("FINANCE", EMBEDDING_VERSION)
    assert [Path(f["abspath"]).name for f in to_embed] == ["a1.txt"]
    # Its chunks left the shard with the rebuild, so a plain append is correct.
    assert db.domain_needs_full_rebuild("FINANCE", EMBEDDING_VERSION) is False


def test_no_rebuild_while_missing_leaves_the_shard_as_it_was(env):
    """Without a rebuild in between the shard never lost the file's chunks: once the file is
    back, nothing is dirty and the shard is consistent with the database again."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    _simulate_rebuild(db, "FINANCE")
    embedded = _embedding_state(db, "a1.txt")

    before = _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    assert db.get_domains_needing_embedding(EMBEDDING_VERSION) == ["FINANCE"]

    _move_back(folder_a, away, "a1.txt", before)
    result = _run(settings, db)

    assert db.get_domains_needing_embedding(EMBEDDING_VERSION) == []
    assert _embedding_state(db, "a1.txt") == embedded
    assert result.files_restored == 1
    assert len(db.get_files_with_text_for_domain("FINANCE")) == 2


def test_returning_file_with_purged_text_is_parsed_again(env):
    """polder-filesystem-purge-full-text clears the text of missing rows; a returning file then
    has nothing to restore and is parsed again (a resume, not a restore)."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)

    before = _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    # The statement cli/purge_full_text.py runs.
    db._execute("UPDATE files SET full_text = NULL, text_hash = NULL WHERE status = 'missing'")
    _move_back(folder_a, away, "a1.txt", before)

    stub = StubClassifier()
    result = PipelineOrchestrator(settings, db, classifier=stub).run()

    row = _row(db, "a1.txt")
    assert row["status"] == "active"
    assert "kiwi" in (db.get_full_text(row["id"]) or "")
    assert stub.calls == 1
    assert (result.files_resumed, result.files_restored, result.files_skipped) == (1, 0, 1)
    assert "FINANCE" in result.domains_touched


def test_dry_run_counts_restored_but_writes_nothing(env):
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    before = _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    _move_back(folder_a, away, "a1.txt", before)

    snapshot = db.get_files_index()
    result = _run(settings, db, dry_run=True)

    assert result.status == "dry-run"
    assert "FINANCE" in result.domains_touched
    assert (result.files_restored, result.files_skipped) == (1, 1)
    assert _row(db, "a1.txt")["status"] == "missing"
    assert db.get_files_index() == snapshot


def test_returning_file_changed_while_away_is_reparsed(env):
    """Different size: the changed path re-parses it, and storing the new text makes it active.
    Already worked before #259; pinned so the restore path does not take it over."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    (away / "a1.txt").write_text(
        "Invoice about the kiwi harvest, revised twice.\n", encoding="utf-8"
    )
    os.replace(away / "a1.txt", folder_a / "a1.txt")

    result = _run(settings, db)

    row = _row(db, "a1.txt")
    assert row["status"] == "active"
    assert "revised twice" in (db.get_full_text(row["id"]) or "")
    assert "FINANCE" in result.domains_touched
    assert (result.files_changed, result.files_restored) == (1, 0)


def test_returning_file_with_only_a_new_mtime_is_restored(env):
    """Same bytes, new mtime: the hash check proves the content unchanged. The file is restored,
    and its domain is touched like any other restore."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    _move_out(folder_a, away, "a1.txt")
    _run(settings, db)
    stat = (away / "a1.txt").stat()
    os.utime(away / "a1.txt", (stat.st_atime, stat.st_mtime + 60))
    os.replace(away / "a1.txt", folder_a / "a1.txt")

    result = _run(settings, db)

    assert _row(db, "a1.txt")["status"] == "active"
    assert result.domains_touched == ["FINANCE"]
    assert (result.files_restored, result.files_changed, result.files_skipped) == (1, 0, 1)


def test_search_finds_a_folder_switched_back_after_rebuilds(env, bow_embedder, monkeypatch):
    """End to end on a real FAISS shard with the stub embedder: A -> B -> A with the real rebuild
    step after every run, then a search for A's content finds A's document."""
    from polder_agent_filesystem.cli import rebuild_index
    from polder_agent_filesystem.rag import index_manager
    from polder_agent_filesystem.rag.index_manager import IndexManager

    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda config: bow_embedder)
    settings, db, folder_a, folder_b, _away = env

    def run_and_rebuild() -> None:
        _run(settings, db)
        for domain in db.get_domains_needing_embedding(EMBEDDING_VERSION):
            rebuild_index._process_domain(db, domain, settings, force=False)

    def search_finance(query: str) -> list[str]:
        mgr = IndexManager(settings.embeddings, domain="FINANCE")
        mgr.embedder = bow_embedder
        hits = mgr.search_with_embedded_query(bow_embedder.embed([query]), k=5)
        return [Path(h["abspath"]).name for h in hits]

    run_and_rebuild()
    assert search_finance("kiwi harvest")[0] == "a1.txt"

    settings.sources.roots[0].path = str(folder_b)
    run_and_rebuild()
    assert search_finance("kiwi harvest") == []

    settings.sources.roots[0].path = str(folder_a)
    run_and_rebuild()

    hits = search_finance("kiwi harvest")
    assert hits[0] == "a1.txt"
    assert sorted(hits) == ["a1.txt", "a2.txt"]


def _home(db, filename: str) -> tuple[str, str]:
    """Return the file's ``(root_key, relpath)``, with forward slashes in the relpath."""
    rows = db._query(
        "SELECT root_key, relpath FROM files WHERE id = ?", (_row(db, filename)["id"],)
    )
    return rows[0]["root_key"], rows[0]["relpath"].replace("\\", "/")


@pytest.mark.parametrize("touched", [False, True], ids=["unchanged", "new-mtime"])
def test_file_back_under_another_root_moves_to_that_root(env, tmp_path, touched):
    """The old root is gone from the configuration; the file is back under a new one. The row
    must move to the new root, or mark_missing (per scanned root) never sees it again and a
    deleted file stays searchable."""
    settings, db, folder_a, folder_b, _away = env
    _run(settings, db)
    settings.sources.roots[0].path = str(folder_b)
    _run(settings, db)
    assert _row(db, "a1.txt")["status"] == "missing"

    if touched:
        stat = (folder_a / "a1.txt").stat()
        os.utime(folder_a / "a1.txt", (stat.st_atime, stat.st_mtime + 60))
    settings.sources.roots = [SourceRootConfig(key="archive", path=str(tmp_path), enabled=True)]
    result = _run(settings, db)

    assert _home(db, "a1.txt") == ("archive", "folder_a/a1.txt")
    assert _row(db, "a1.txt")["status"] == "active"
    assert result.files_restored == 2

    (folder_a / "a1.txt").unlink()
    gone = _run(settings, db)

    assert _row(db, "a1.txt")["status"] == "missing"
    assert gone.files_missing == 1


def test_returning_file_whose_last_parse_failed_is_parsed_again(env):
    """mark_missing overwrites 'error' with 'missing'. A file whose last outcome was an error
    must not come back 'active' on its old text: it is parsed again, and the parse decides."""
    settings, db, folder_a, _folder_b, away = env
    _run(settings, db)
    row = _row(db, "a1.txt")
    db.mark_error(
        row["id"],
        "parse failed",
        row["parser_version"],
        row["size_bytes"],
        row["mtime"],
        row["content_hash"],
    )

    before = _move_out(folder_a, away, "a1.txt")
    assert _run(settings, db).files_missing == 1
    _move_back(folder_a, away, "a1.txt", before)

    result = _run(settings, db)

    row = _row(db, "a1.txt")
    assert row["error_message"] is None
    assert row["status"] == "active"
    assert (result.files_resumed, result.files_restored, result.files_skipped) == (1, 0, 1)


def test_oversized_file_that_returns_stays_oversized_until_the_cap_allows_it(env):
    """An oversized row that went missing comes back through the oversized branch while it is
    still over the cap, and is parsed once the cap is raised."""
    settings, db, folder_a, _folder_b, away = env
    settings.sources.max_file_size_mb = 1
    (folder_a / "c_large.txt").write_text("kiwi " * 450_000, encoding="utf-8")
    assert _run(settings, db).files_oversized == 1

    before = _move_out(folder_a, away, "c_large.txt")
    _run(settings, db)
    assert _row(db, "c_large.txt")["status"] == "missing"
    _move_back(folder_a, away, "c_large.txt", before)

    still = _run(settings, db)
    assert _row(db, "c_large.txt")["status"] == "oversized"
    assert (still.files_oversized, still.files_restored, still.files_resumed) == (1, 0, 0)

    settings.sources.max_file_size_mb = 10
    raised = _run(settings, db)
    assert _row(db, "c_large.txt")["status"] == "active"
    assert (raised.files_resumed, raised.files_restored) == (1, 0)
