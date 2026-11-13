"""Tests for document dates: capture, migration, and recency boost."""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # legacy layout shim

from polder_agent_filesystem.config import RecencyBoostConfig, SourceRootConfig, SourcesConfig
from polder_agent_filesystem.fetcher.filesystem_fetcher import scan_root
from polder_agent_filesystem.rag.search import apply_recency_boost
from polder_agent_filesystem.storage import database as db_mod
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ScannedFile

DAY = 86400.0
# UNC-style abspath; only used as the database key.
_DOC = "\\\\files.example.test\\share\\a.docx"


@pytest.mark.skipif(
    os.name != "nt" and not hasattr(os.stat("."), "st_birthtime"),
    reason="this filesystem reports no creation time (st_birthtime); the scanner stores None",
)
def test_scanner_captures_creation_time(tmp_path):
    (tmp_path / "doc.docx").write_bytes(b"x" * 200)
    sources = SourcesConfig(roots=[SourceRootConfig(key="t", path=str(tmp_path), enabled=True)])
    files = scan_root(sources.roots[0], sources, {"docx"})
    assert files[0].created is not None  # Windows/macOS: birthtime available
    assert files[0].created > 0


def test_created_stored_and_backfilled(tmp_path):
    db = Database(":memory:")
    db.initialize()
    sf = ScannedFile(
        root_key="t",
        abspath=_DOC,
        relpath="a.docx",
        extension="docx",
        size_bytes=1,
        mtime=1000.0,
        created=900.0,
    )
    fid = db.insert_file(sf, "h")
    row = db.get_files_index()[_DOC]
    assert row["file_created"] == 900.0

    # Backfill helper for rows from pre-migration runs
    db._execute("UPDATE files SET file_created = NULL WHERE id = ?", (fid,))
    db.set_file_created(fid, 901.0)
    assert db.get_files_index()[_DOC]["file_created"] == 901.0
    db.close()


def test_migration_adds_column_to_old_db(tmp_path):
    old_db = tmp_path / "old.db"
    old_schema = db_mod.SCHEMA.replace("    file_created REAL,\n", "")
    assert "file_created" not in old_schema
    conn = sqlite3.connect(str(old_db))
    conn.executescript(old_schema)
    conn.close()

    db = Database(old_db)
    db.initialize()  # must add the missing column idempotently
    cols = {r["name"] for r in db._query("PRAGMA table_info(files)")}
    assert "file_created" in cols
    db.close()


def test_recency_boost_prefers_recent_near_ties():
    now = 1_000_000_000.0
    hits = [
        {"score": 0.80, "mtime": now - 10 * 365 * DAY},  # 10 years old
        {"score": 0.78, "mtime": now - 1 * DAY},  # yesterday
    ]
    cfg = RecencyBoostConfig(enabled=True, weight=0.1, half_life_days=365)
    apply_recency_boost(hits, cfg, now_ts=now)
    hits.sort(key=lambda h: h["score"], reverse=True)
    # The fresh document overtakes the near-tied old one...
    assert hits[0]["raw_score"] == 0.78
    # ...but raw similarity is preserved for transparency
    assert hits[1]["raw_score"] == 0.80


def test_recency_boost_never_dominates_semantics():
    now = 1_000_000_000.0
    hits = [
        {"score": 0.90, "mtime": now - 10 * 365 * DAY},  # old but very relevant
        {"score": 0.60, "mtime": now},  # new but weak match
    ]
    apply_recency_boost(hits, RecencyBoostConfig(weight=0.1, half_life_days=365), now_ts=now)
    hits.sort(key=lambda h: h["score"], reverse=True)
    assert hits[0]["raw_score"] == 0.90  # semantics still win


def test_recency_boost_disabled_is_noop():
    hits = [{"score": 0.5, "mtime": 100.0}]
    apply_recency_boost(hits, RecencyBoostConfig(enabled=False), now_ts=200.0)
    assert hits[0]["score"] == 0.5
    assert "raw_score" not in hits[0]


def test_recency_boost_handles_missing_mtime():
    hits = [{"score": 0.5}]
    apply_recency_boost(hits, RecencyBoostConfig(enabled=True), now_ts=200.0)
    assert hits[0]["score"] == 0.5  # untouched, no crash
