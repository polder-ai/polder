"""Storage layer tests: lifecycle, generations, rollback, embed-dirty logic."""

import sqlite3
from pathlib import Path

import pytest

from polder_agent_filesystem.storage.database import Database, compute_text_hash
from polder_agent_filesystem.storage.models import ClassificationResult, ScannedFile

# Windows-share style root (UNC); the abspath is just the database key here.
_ROOT = "\\\\files.example.test\\test\\"
_DOC = f"{_ROOT}doc.docx"


@pytest.fixture
def db():
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _scanned(abspath=_DOC, ext="docx") -> ScannedFile:
    return ScannedFile(
        root_key="test",
        abspath=abspath,
        relpath=abspath.removeprefix(_ROOT),
        extension=ext,
        size_bytes=100,
        mtime=1000.0,
    )


def _insert_processed(db, abspath=_DOC, domain="finance") -> int:
    fid = db.insert_file(_scanned(abspath), "hash-1")
    db.update_after_parse(fid, "text v1", 1, 100, 1000.0, "hash-1")
    db.update_after_classify(
        fid, ClassificationResult(domain=domain, confidence=0.9, input_hash="ih-1"), 1
    )
    return fid


def test_insert_and_index(db):
    fid = db.insert_file(_scanned(), "hash-1")
    index = db.get_files_index()
    assert _DOC in index
    assert index[_DOC]["id"] == fid
    assert index[_DOC]["parser_version"] is None


def test_count_failed_files_counts_only_files_whose_parse_failed(db):
    """What ``--retry-failed`` parses again (issue #402): status ``error``, nothing else."""
    assert db.count_failed_files() == 0
    failed = _insert_processed(db, abspath="/srv/share/a.docx")
    _insert_processed(db, abspath="/srv/share/b.docx")
    _mark_error(db, failed)
    assert db.count_failed_files() == 1


def test_parse_nulls_embed_sentinel(db):
    fid = _insert_processed(db)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    assert db.get_files_to_embed_for_domain("finance", 1) == []
    db.update_after_parse(fid, "text v2", 1, 120, 1100.0, "hash-2")
    dirty = db.get_files_to_embed_for_domain("finance", 1)
    assert len(dirty) == 1
    assert dirty[0]["id"] == fid


def test_archive_and_rollback(db):
    fid = _insert_processed(db)
    db.archive_generation(fid, keep=1)
    db.update_after_parse(fid, "text v2", 2, 120, 1100.0, "hash-2")
    db.update_after_classify(
        fid, ClassificationResult(domain="hr", confidence=0.8, input_hash="ih-2"), 1
    )

    assert db.rollback_file(fid) is True
    assert db.get_full_text(fid) == "text v1"
    row = db.get_files_index()[_DOC]
    assert row["domain"] == "finance"
    # hr shard now holds stale chunks -> flagged via prev_domain
    assert "hr" in db.get_domains_needing_embedding(1)
    # Only one generation was kept; second rollback has nothing left
    assert db.rollback_file(fid) is False


def test_generation_pruning(db):
    fid = _insert_processed(db)
    for i in range(3):
        db.archive_generation(fid, keep=1)
        db.update_after_parse(fid, f"text v{i + 2}", 1, 100, 1000.0 + i, f"h{i}")
    # keep=1 -> exactly one archived generation survives
    rows = db._query("SELECT COUNT(*) AS c FROM file_versions WHERE file_id = ?", (fid,))
    assert rows[0]["c"] == 1


def test_domain_move_marks_both_shards(db):
    fid = _insert_processed(db, domain="finance")
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    db.update_after_classify(
        fid, ClassificationResult(domain="hr", confidence=0.95, input_hash="ih-2"), 1
    )
    domains = db.get_domains_needing_embedding(1)
    assert "finance" in domains  # stale chunks to remove
    assert "hr" in domains  # moved file must be embedded into the NEW shard
    to_embed = db.get_files_to_embed_for_domain("hr", 1)
    assert len(to_embed) == 1
    assert to_embed[0]["id"] == fid
    assert db.domain_needs_full_rebuild("finance", 1) is True
    assert db.domain_needs_full_rebuild("hr", 1) is True
    db.finalize_domain_rebuild("finance")
    assert db.domain_needs_full_rebuild("finance", 1) is False
    # Old-shard cleanup must NOT lose the new-shard work: the file stays
    # pending for hr until that shard is rebuilt and it is re-embedded.
    assert "hr" in db.get_domains_needing_embedding(1)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    db.finalize_domain_rebuild("hr")
    assert db.get_domains_needing_embedding(1) == []


def test_missing_files(db):
    fid = _insert_processed(db)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    affected = db.mark_missing("test", seen_abspaths=set())
    assert affected == ["finance"]
    assert db.domain_needs_full_rebuild("finance", 1) is True
    assert db.get_files_with_text_for_domain("finance") == []  # missing excluded


def _mark_unsupported(db, fid, **overrides):
    args = {
        "message": "unsupported format: password-protected (encrypted) file",
        "parser_version": 6,
        "size_bytes": 321,
        "mtime": 2000.0,
        "content_hash": "hash-2",
    }
    args.update(overrides)
    return db.mark_unsupported(fid, **args)


def test_mark_unsupported_stores_the_verdict_and_drops_the_text(db):
    fid = _insert_processed(db)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))

    _mark_unsupported(db, fid)

    row = db._query("SELECT * FROM files WHERE id = ?", (fid,))[0]
    assert row["status"] == "unsupported"
    assert row["error_message"] == "unsupported format: password-protected (encrypted) file"
    # The partition decides "unchanged" from exactly these four values.
    assert (row["parser_version"], row["size_bytes"], row["mtime"], row["content_hash"]) == (
        6,
        321,
        2000.0,
        "hash-2",
    )
    assert (row["full_text"], row["text_hash"], row["embedded_text_hash"]) == (None, None, None)
    assert db.get_files_with_text_for_domain("finance") == []


def test_mark_unsupported_deletes_the_archived_generations(db):
    """The old text of a file that is now unreadable must not wait in file_versions: nothing
    would ever delete it, and a rollback would put it back."""
    fid = _insert_processed(db)
    db.archive_generation(fid, keep=3)
    db.update_after_parse(fid, "text v2", 1, 100, 1000.0, "hash-2")
    # New text is a generation once classified (issue #400 resets the version on a parse).
    db.update_after_classify(
        fid, ClassificationResult(domain="finance", confidence=0.9, input_hash="ih-2"), 1
    )
    db.archive_generation(fid, keep=3)
    other = _insert_processed(db, abspath=f"{_ROOT}other.docx")
    db.archive_generation(other, keep=3)
    count = "SELECT COUNT(*) AS c FROM file_versions WHERE file_id = ?"
    assert db._query(count, (fid,))[0]["c"] == 2

    _mark_unsupported(db, fid)

    assert db._query(count, (fid,))[0]["c"] == 0
    assert db.rollback_file(fid) is False
    assert db.get_full_text(fid) is None
    assert db._query(count, (other,))[0]["c"] == 1  # other files keep theirs


def test_mark_unsupported_removes_an_embedded_file_from_its_shard(db):
    fid = _insert_processed(db)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    assert db.get_domains_needing_embedding(1) == []

    assert _mark_unsupported(db, fid) == "finance"

    # Same path a domain move takes: prev_domain puts the shard on the rebuild
    # list and forces a FULL rebuild, because FAISS cannot delete a point.
    assert db.get_domains_needing_embedding(1) == ["finance"]
    assert db.domain_needs_full_rebuild("finance", 1) is True
    assert db.get_files_to_embed_for_domain("finance", 1) == []
    db.finalize_domain_rebuild("finance")
    assert db.domain_needs_full_rebuild("finance", 1) is False
    assert db.get_domains_needing_embedding(1) == []
    row = db._query("SELECT embedding_version FROM files WHERE id = ?", (fid,))[0]
    assert row["embedding_version"] is None  # nothing of it is in the shard any more


def test_mark_unsupported_drops_the_files_image_refs(db):
    """Images the file yielded before are no longer its own; another file keeps its refs."""
    fid = _insert_processed(db)
    other = f"{_ROOT}other.docx"
    db.upsert_media_for_file(_DOC, [_media()])
    db.upsert_media_for_file(other, [_media()])

    _mark_unsupported(db, fid)

    assert db.get_media_for_file(_DOC) == []
    assert [r["media_id"] for r in db.get_media_for_file(other)] == ["a" * 64]


class _FailingConnection:
    """The real connection, except that the statement containing ``fail_on`` raises."""

    def __init__(self, conn, fail_on: str):
        self._conn = conn
        self._fail_on = fail_on

    def execute(self, sql, params=()):
        if self._fail_on in sql:
            raise sqlite3.OperationalError("disk I/O error")
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("fail_on", ["DELETE FROM file_versions", "DELETE FROM media_refs"])
def test_mark_unsupported_is_all_or_nothing(db, fail_on):
    """A failure halfway must not leave a file marked unsupported (and so skipped by every
    later run) while its old text still waits in file_versions or its images stay served."""
    fid = _insert_processed(db)
    db.archive_generation(fid, keep=3)
    db.upsert_media_for_file(_DOC, [_media()])
    real = db._conn
    db._conn = _FailingConnection(real, fail_on)
    try:
        with pytest.raises(sqlite3.OperationalError):
            _mark_unsupported(db, fid)
    finally:
        db._conn = real

    row = db._query("SELECT status, full_text FROM files WHERE id = ?", (fid,))[0]
    assert (row["status"], row["full_text"]) == ("active", "text v1")
    versions = db._query("SELECT COUNT(*) AS c FROM file_versions WHERE file_id = ?", (fid,))
    assert versions[0]["c"] == 1
    assert len(db.get_media_for_file(_DOC)) == 1


def _mark_error(db, fid, **overrides):
    args = {
        "message": "parsing took longer than 600 s and was stopped (parsers.file_timeout_s)",
        "parser_version": 6,
        "size_bytes": 321,
        "mtime": 2000.0,
        "content_hash": "hash-2",
    }
    args.update(overrides)
    return db.mark_error(fid, **args)


def test_mark_error_stores_what_the_partition_needs_and_drops_text_and_images(db):
    """Issue #244: an unchanged failed file is not parsed again, and a changed file that fails
    stops answering from its old text and images; its archived generations stay."""
    fid = _insert_processed(db)
    db.archive_generation(fid, keep=3)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    db.upsert_media_for_file(_DOC, [_media()])

    assert _mark_error(db, fid) == "finance"

    row = db._query("SELECT * FROM files WHERE id = ?", (fid,))[0]
    assert row["status"] == "error"
    assert (row["parser_version"], row["size_bytes"], row["mtime"], row["content_hash"]) == (
        6,
        321,
        2000.0,
        "hash-2",
    )
    assert (row["full_text"], row["text_hash"], row["embedded_text_hash"]) == (None, None, None)
    assert db.get_media_for_file(_DOC) == []
    assert db.domain_needs_full_rebuild("finance", 1) is True
    versions = db._query("SELECT COUNT(*) AS c FROM file_versions WHERE file_id = ?", (fid,))
    assert versions[0]["c"] == 1
    db.finalize_domain_rebuild("finance")
    row = db._query("SELECT embedding_version FROM files WHERE id = ?", (fid,))[0]
    assert row["embedding_version"] is None


def test_touching_a_failed_file_keeps_it_failed(db):
    fid = db.insert_file(_scanned(), "hash-1")
    _mark_error(db, fid)

    db.touch_file(fid, 3000.0)

    assert db._query("SELECT status FROM files WHERE id = ?", (fid,))[0]["status"] == "error"


def test_mark_oversized_drops_the_files_image_refs(db):
    fid = _insert_processed(db)
    db.upsert_media_for_file(_DOC, [_media()])

    db.mark_oversized(fid, "over the size cap", _scanned())

    assert db.get_media_for_file(_DOC) == []
    assert db.get_full_text(fid) is None


def test_mark_unsupported_of_a_never_embedded_file_leaves_every_shard_alone(db):
    fid = _insert_processed(db)  # parsed and classified, but never embedded

    assert _mark_unsupported(db, fid) is None

    assert db.get_domains_needing_embedding(1) == []
    assert db.domain_needs_full_rebuild("finance", 1) is False


def test_an_unsupported_file_that_is_deleted_becomes_missing(db):
    fid = db.insert_file(_scanned(), "hash-1")
    _mark_unsupported(db, fid)

    db.mark_missing("test", seen_abspaths=set())

    assert db._query("SELECT status FROM files WHERE id = ?", (fid,))[0]["status"] == "missing"


def test_touching_an_unsupported_file_keeps_it_unsupported(db):
    fid = db.insert_file(_scanned(), "hash-1")
    _mark_unsupported(db, fid)

    db.touch_file(fid, 3000.0)

    row = db._query("SELECT status, mtime FROM files WHERE id = ?", (fid,))[0]
    assert (row["status"], row["mtime"]) == ("unsupported", 3000.0)


def test_stats_count_unsupported_files(db):
    fid = db.insert_file(_scanned(), "hash-1")
    _mark_unsupported(db, fid)
    stats = db.get_stats()
    assert (stats["unsupported"], stats["errors"], stats["total"]) == (1, 0, 1)


def test_embedding_version_bump_triggers_rebuild(db):
    fid = _insert_processed(db)
    db.mark_embedded(fid, 1, compute_text_hash("text v1"))
    assert db.domain_needs_full_rebuild("finance", 1) is False
    assert db.domain_needs_full_rebuild("finance", 2) is True
    assert "finance" in db.get_domains_needing_embedding(2)


def test_classification_cache_roundtrip(db):
    fid = _insert_processed(db)
    ih, domain, conf = db.get_classification_cache(fid)
    assert ih == "ih-1"
    assert domain == "finance"
    assert conf == 0.9


def test_run_administration(db):
    from polder_agent_filesystem.storage.models import PipelineRunResult

    run_id = db.start_run()
    result = PipelineRunResult(status="done", files_scanned=10, files_new=3, files_skipped=7)
    db.finish_run(run_id, result)
    last = db.get_last_run()
    assert last["status"] == "done"
    assert last["files_new"] == 3


# --- media / media_refs ---


def _media(media_id="a" * 64, file_name="image1.png", position=0, ocr="button") -> dict:
    return {
        "media_id": media_id,
        "ext": "png",
        "mime": "image/png",
        "byte_size": 49353,
        "width": 128,
        "height": 128,
        "ocr_text": ocr,
        "file_name": file_name,
        "position": position,
    }


def test_media_roundtrip_for_one_file(db):
    path = _DOC
    db.upsert_media_for_file(path, [_media(), _media("b" * 64, "image2.png", 1)])
    rows = db.get_media_for_file(path)
    assert [r["file_name"] for r in rows] == ["image1.png", "image2.png"]
    assert rows[0]["media_id"] == "a" * 64
    assert rows[0]["mime"] == "image/png"
    assert rows[0]["caption"] == ""  # filled by VLM captioning later
    assert db.get_media("a" * 64)["ocr_text"] == "button"
    assert db.get_media("c" * 64) is None


def test_reparse_replaces_the_refs_of_that_file_only(db):
    """A document that lost a screenshot must stop claiming it — but another
    document referencing the same image keeps its ref."""
    a, b = f"{_ROOT}a.docx", f"{_ROOT}b.docx"
    db.upsert_media_for_file(a, [_media(), _media("b" * 64, "image2.png", 1)])
    db.upsert_media_for_file(b, [_media()])

    db.upsert_media_for_file(a, [_media()])  # image2 removed from a

    assert [r["media_id"] for r in db.get_media_for_file(a)] == ["a" * 64]
    assert [r["media_id"] for r in db.get_media_for_file(b)] == ["a" * 64]
    # The media row itself survives, it is simply unreferenced now.
    assert db.get_media("b" * 64) is not None


def test_upsert_is_idempotent_and_keeps_existing_ocr(db):
    path = _DOC
    db.upsert_media_for_file(path, [_media(ocr="full OCR text")])
    # Second document harvests the same bytes but Tesseract was unavailable.
    db.upsert_media_for_file(f"{_ROOT}other.docx", [_media(ocr="")])

    assert db.get_media("a" * 64)["ocr_text"] == "full OCR text"
    assert len(db.get_media_for_file(path)) == 1


def test_empty_media_list_clears_the_files_refs(db):
    path = _DOC
    db.upsert_media_for_file(path, [_media()])
    db.upsert_media_for_file(path, [])
    assert db.get_media_for_file(path) == []


# --- ref counts for the query-time boilerplate filter ------------------------


def test_count_media_refs_answers_a_whole_set_in_one_query(db):
    """One query per answer, not one per image: the filter sits in the latency
    path of every /search and /ask."""
    for i in range(3):
        db.upsert_media_for_file(f"{_ROOT}doc{i}.docx", [_media()])
    db.upsert_media_for_file(f"{_ROOT}unique.docx", [_media("b" * 64, "image2.png")])

    queries: list[str] = []
    original = db._query
    db._query = lambda sql, params=(): (queries.append(sql), original(sql, params))[1]

    counts = db.count_media_refs({"a" * 64, "b" * 64, "c" * 64})

    db._query = original
    assert counts["a" * 64] == 3
    assert counts["b" * 64] == 1
    assert "c" * 64 not in counts, "an id without refs is simply absent"
    assert len(queries) == 1


def test_count_media_refs_counts_sources_not_rows(db):
    """Two images from the SAME document are one referencing source."""
    db.upsert_media_for_file(
        _DOC, [_media(file_name="image1.png"), _media(file_name="image2.png", position=1)]
    )
    assert db.count_media_refs(["a" * 64]) == {"a" * 64: 1}


def test_count_media_refs_of_nothing_is_empty(db):
    assert db.count_media_refs([]) == {}
    assert db.count_media_refs(["", None]) == {}


# --- read-only open for --dry-run --------------------------------------------


def _db_fingerprint(path: Path) -> tuple[int, float, str]:
    """Identity of the database file itself (size, mtime, content hash)."""
    import hashlib

    stat = path.stat()
    return stat.st_size, stat.st_mtime, hashlib.sha256(path.read_bytes()).hexdigest()


def test_read_only_open_leaves_the_database_file_untouched(tmp_path):
    """A dry-run used to rewrite the whole database file just to look at it.

    SQLite may still create the transient -shm/-wal pair next to a WAL
    database; the database file itself must stay byte-identical.
    """
    path = tmp_path / "filesystem.db"
    writable = Database(path)
    writable.initialize()
    _insert_processed(writable)
    writable.close()

    before = _db_fingerprint(path)
    ro = Database(path)
    ro.initialize(read_only=True)

    assert ro.read_only is True
    assert len(ro.get_files_index()) == 1  # reads work
    assert ro.get_last_run() is None
    ro.close()
    assert _db_fingerprint(path) == before


def test_read_only_connection_refuses_writes(tmp_path):
    import sqlite3

    path = tmp_path / "filesystem.db"
    writable = Database(path)
    writable.initialize()
    writable.close()

    ro = Database(path)
    ro.initialize(read_only=True)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro.start_run()
    ro.close()


def test_read_only_open_of_a_missing_file_fails_instead_of_creating_one(tmp_path):
    import sqlite3

    path = tmp_path / "does-not-exist.db"
    with pytest.raises(sqlite3.OperationalError):
        Database(path).initialize(read_only=True)
    assert not path.exists()


def test_read_only_in_memory_is_refused_as_nonsense():
    with pytest.raises(ValueError, match="in-memory"):
        Database(":memory:").initialize(read_only=True)


def test_a_path_with_spaces_still_opens_read_only(tmp_path):
    """as_uri() percent-encodes; a hand-built 'file:' + path would not."""
    folder = tmp_path / "My Data #1"
    folder.mkdir()
    path = folder / "filesystem.db"
    writable = Database(path)
    writable.initialize()
    writable.close()

    ro = Database(path)
    ro.initialize(read_only=True)
    assert ro.get_stats()["total"] == 0
    ro.close()


def test_potential_domains(db):
    fid = _insert_processed(db)
    db.add_potential_domain(fid, "legal", 0.8, "contract template")
    db.add_potential_domain(fid, "legal", 0.7, "another one")
    summary = db.get_potential_domains_summary()
    assert summary[0]["suggested_domain"] == "legal"
    assert summary[0]["count"] == 2


# --- Run progress (#225) ---

_OLD_PIPELINE_RUNS = """
CREATE TABLE pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    files_scanned INTEGER DEFAULT 0,
    files_new INTEGER DEFAULT 0,
    files_changed INTEGER DEFAULT 0,
    files_resumed INTEGER DEFAULT 0,
    files_skipped INTEGER DEFAULT 0,
    files_missing INTEGER DEFAULT 0,
    files_failed INTEGER DEFAULT 0,
    error_message TEXT
);
"""

_PROGRESS_COLUMNS = {"phase", "files_done", "files_total", "pid", "rebuild_status"}


def test_an_old_pipeline_runs_table_gets_the_progress_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_PIPELINE_RUNS)
    conn.execute(
        "INSERT INTO pipeline_runs (started_at, status, files_new) VALUES ('2026-01-01', 'done', 4)"
    )
    conn.commit()
    conn.close()

    db = Database(path)
    db.initialize()
    last = db.get_last_run()
    db.close()

    assert set(last) >= _PROGRESS_COLUMNS
    assert (last["status"], last["files_new"], last["rebuild_status"]) == ("done", 4, None)


def test_a_migration_that_lost_the_race_to_another_process_is_tolerated(tmp_path):
    """Two processes opening an old database at once: the second ALTER finds the column."""
    db = Database(tmp_path / "race.db")
    db.initialize()
    real = db._conn

    class _StalePragma:
        """Answers the pipeline_runs column query as it looked before the other process."""

        def execute(self, sql, *args):
            if sql == "PRAGMA table_info(pipeline_runs)":
                return iter([{"name": "id"}])
            return real.execute(sql, *args)

    db._conn = _StalePragma()  # type: ignore[assignment]
    try:
        db._run_migrations()  # every ALTER hits "duplicate column name"
    finally:
        db._conn = real
        db.close()


def test_start_run_closes_runs_whose_process_is_gone(db):
    alive = {111}

    def pid_alive(pid):
        return pid in alive

    live = db.start_run(111, pid_alive=pid_alive)
    dead = db.start_run(222, pid_alive=pid_alive)
    no_pid = db.start_run(None, pid_alive=pid_alive)
    waiting = db.start_run(333, pid_alive=pid_alive)
    from polder_agent_filesystem.storage.models import PipelineRunResult

    db.finish_run(waiting, PipelineRunResult(status="done"), rebuild_follows=True)

    new = db.start_run(444, pid_alive=pid_alive)

    assert db.get_run(live)["status"] == "running"
    assert db.get_run(dead)["status"] == "interrupted"
    assert db.get_run(no_pid)["status"] == "interrupted"
    assert db.get_run(dead)["error_message"]
    assert (db.get_run(waiting)["status"], db.get_run(waiting)["rebuild_status"]) == (
        "done",
        "interrupted",
    )
    row = db.get_run(new)
    assert (row["status"], row["phase"], row["pid"]) == ("running", "scan", 444)


def test_finish_run_marks_the_rebuild_pending_in_the_same_update(db):
    from polder_agent_filesystem.storage.models import PipelineRunResult

    follows = db.start_run(1, pid_alive=lambda _pid: True)
    db.finish_run(follows, PipelineRunResult(status="done"), rebuild_follows=True)
    alone = db.start_run(1, pid_alive=lambda _pid: True)
    db.finish_run(alone, PipelineRunResult(status="done"))
    failed = db.start_run(1, pid_alive=lambda _pid: True)
    db.finish_run(failed, PipelineRunResult(status="failed"), rebuild_follows=True)

    assert (db.get_run(follows)["rebuild_status"], db.get_run(follows)["phase"]) == (
        "pending",
        "embed",
    )
    assert db.get_run(alone)["rebuild_status"] is None
    assert db.get_run(failed)["rebuild_status"] is None  # no rebuild after a failed run


def test_set_rebuild_rejects_an_unknown_status(db):
    run_id = db.start_run(1, pid_alive=lambda _pid: True)
    with pytest.raises(ValueError, match="unknown rebuild status"):
        db.set_rebuild(run_id, "finished")
