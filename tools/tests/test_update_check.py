"""Tests for tools/update_check.py: the update test of the data folder (#471).

Offline: a temporary data folder, synthetic documents written by the test, a stand-in classifier
and embedder. The CI job ``update`` runs the seed side with the previous release's code from its
git tag; here both sides run this checkout's code, and the test makes the data folder look like
the previous release's (an older Word parser version, no keyword index on disk). The test also
proves that the check bites: a broken migration, a lost profile, an unreadable shard, and a
migration that drops the chat history each fail it.

    uv run pytest tools/tests/test_update_check.py -q
"""

from __future__ import annotations

import contextlib
import importlib.util
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "tools" / "update_check.py"

#: The part of the gateway schema ``seed_threads`` writes to, as migration 000015 leaves it.
THREADS_SCHEMA = """
CREATE TABLE users (id TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL);
CREATE TABLE threads (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
                      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                      message_count INTEGER NOT NULL DEFAULT 0,
                      has_special INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, role TEXT NOT NULL,
                       content TEXT NOT NULL, mode TEXT NOT NULL,
                       created_at INTEGER NOT NULL);
CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL,
                           updated_at INTEGER NOT NULL, updated_by TEXT NOT NULL);
"""


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("update_check", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["update_check"] = module
    spec.loader.exec_module(module)
    return module


uc = _module()


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """A data folder seeded by this checkout, then aged to look like the previous release's."""
    data_dir = tmp_path / "data"
    corpus = tmp_path / "corpus"
    threads_db = data_dir / "db" / "threads.db"
    for name in ("POLDER_PROFILE", "POLDER_FILESYSTEM_CONFIG", "POLDER_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POLDER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("POLDER_FILESYSTEM_ROOT", str(corpus))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    threads_db.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(threads_db)) as conn:
        conn.executescript(THREADS_SCHEMA)
    uc.seed(data_dir, corpus, threads_db)
    _age(data_dir)
    return data_dir, corpus, threads_db


def _age(data_dir: Path) -> None:
    """Make the folder look like 0.1.0-rc.1 wrote it: docx parser 7, no keyword index files."""
    index = data_dir / "index" / "filesystem"
    with contextlib.closing(sqlite3.connect(index / "filesystem.db")) as conn, conn:
        conn.execute("UPDATE files SET parser_version = 7 WHERE extension = 'docx'")
    removed = [path for path in index.glob("*_kw_*.sqlite") if path.unlink() is None]
    assert removed, "the seed wrote no keyword index to remove"


def test_previous_release_folder_passes(folder, caplog) -> None:
    data_dir, corpus, threads_db = folder
    report = uc.check(data_dir, corpus, threads_db)
    assert report.problems == []
    notes = "\n".join(report.notes)
    assert "state.json keeps profile" in notes
    assert "built in memory" in notes
    assert "1 document(s) read again by a newer parser: invoice.docx" in notes
    assert "backfilled the keyword index" in notes
    assert "threads.db keeps the thread" in notes


def test_only_a_backfill_line_counts_as_a_keyword_index_backfill() -> None:
    saved = "[finance] Saved shard (3 vectors); keyword index written (3 chunks)"
    backfill = "[finance] Old shard: keyword index written (3 chunks)"
    assert not uc._has_backfill_line(saved)
    assert uc._has_backfill_line(backfill)
    assert uc._has_backfill_line(f"{saved}\n{backfill}\n")


def test_a_migration_that_empties_the_agent_database_fails(folder, monkeypatch) -> None:
    from polder_agent_filesystem.storage.database import Database

    original = Database._run_migrations

    def broken(self: Any) -> None:
        original(self)
        self._connection.execute("DELETE FROM files")

    monkeypatch.setattr(Database, "_run_migrations", broken)
    with pytest.raises(uc.UpdateCheckError, match="lost documents"):
        uc.check(*folder)


def test_a_parser_bump_that_is_not_applied_fails(folder, monkeypatch) -> None:
    from polder_agent_filesystem.pipeline import orchestrator

    # A broken reparse decision: the bumped Word file is never read again.
    monkeypatch.setattr(orchestrator, "needs_reparse", lambda stored, extension: False)
    with pytest.raises(uc.UpdateCheckError, match="read again"):
        uc.check(*folder)


def test_a_shard_format_this_build_cannot_load_fails(folder, monkeypatch) -> None:
    from polder_agent_filesystem.rag import index_manager

    def unreadable(path: Any) -> Any:
        raise ValueError("unknown shard metadata format")

    monkeypatch.setattr(index_manager, "load_shard_metadata", unreadable)
    with pytest.raises(uc.UpdateCheckError, match="index does not load"):
        uc.check(*folder)


def test_a_lost_profile_fails(folder, monkeypatch) -> None:
    from polder_sdk import profile

    monkeypatch.setattr(profile, "STATE_FILE_NAME", "state-v2.json")
    with pytest.raises(uc.UpdateCheckError, match="lost the recorded profile"):
        uc.check(*folder)


def test_a_migration_that_drops_the_messages_fails(folder) -> None:
    data_dir, corpus, threads_db = folder
    with contextlib.closing(sqlite3.connect(threads_db)) as conn, conn:
        conn.execute("DELETE FROM messages")
    with pytest.raises(uc.UpdateCheckError, match="messages changed"):
        uc.check(data_dir, corpus, threads_db)


def test_the_environment_must_name_the_folders(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)
    with pytest.raises(uc.UpdateCheckError, match="POLDER_DATA_DIR"):
        uc.check(tmp_path / "data", tmp_path / "corpus")


def test_the_embedder_is_deterministic_and_normalized() -> None:
    import numpy as np

    first = uc.HashingEmbedder().embed(["Invoice INV-2026-0042", "Invoice INV-2026-0042"])
    assert first.shape == (2, uc.DIMENSION)
    assert np.allclose(first[0], first[1])
    assert np.isclose(float(np.linalg.norm(first[0])), 1.0)
