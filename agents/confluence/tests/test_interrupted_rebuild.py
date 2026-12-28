"""An interrupted index run followed by an ordinary one gives the index of one whole run (#532).

A kill is simulated at every step that leaves a trace: each file that save() swaps into place and
each row that is marked in the database. A real SQLite database and real FAISS files, a fake
embedder. Points 2 to 4 of the issue.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import yaml

from polder_agent_confluence.cli import rebuild_index
from polder_agent_confluence.config import EmbeddingsConfig, Settings
from polder_agent_confluence.rag import embedder as embedder_mod
from polder_agent_confluence.rag import index_manager
from polder_agent_confluence.rag.index_manager import IndexManager, _shard_paths
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EMBEDDING_VERSION
from polder_sdk import shard_files
from polder_sdk.shard_index import keyword_path

KEY = "HANDBOOK"


class _Killed(BaseException):
    """Stands in for SIGKILL: no handler for ordinary errors catches it."""


class _Embedder:
    dimension = 8

    def __init__(self) -> None:
        self.embedded = 0
        self.generation = 0  # another one gives other vectors for the same text

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        self.embedded += len(texts)
        return self.vectors(texts, self.generation)

    @staticmethod
    def vectors(texts: list[str], generation: int = 0) -> np.ndarray:
        rows = [hashlib.blake2b(t.encode("utf-8"), digest_size=8).digest() for t in texts]
        return np.array([list(row) for row in rows], dtype="float32") + generation


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> _Embedder:
    fake = _Embedder()
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: fake)
    monkeypatch.setattr(embedder_mod, "get_corpus_embedder", lambda _config: fake)
    return fake


@pytest.fixture
def settings(tmp_path: Path, embedder: _Embedder) -> Settings:
    result = Settings()
    result.embeddings = EmbeddingsConfig(model="model-a", index_dir=str(tmp_path / "index"))
    return result


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    database.upsert_space(KEY)
    for i in range(3):
        _add(database, i)
    yield database
    database.close()


def _add(db: Database, i: int, text: str = "") -> None:
    db.upsert_page(KEY, str(i), "Page", text or f"text of page {i}", 1)


def _planned(db: Database, settings: Settings) -> list[str]:
    """The shards an ordinary run visits, as main() plans them."""
    visits = rebuild_index._shards_to_visit(settings, db.get_all_known_spaces())
    return sorted(set(db.get_spaces_needing_embedding(EMBEDDING_VERSION)) | set(visits))


def _ordinary_run(db: Database, settings: Settings) -> None:
    for key in _planned(db, settings):
        rebuild_index._process_space(db, key, settings, False)


def _expected(db: Database) -> list[tuple[str, str]]:
    rows = db.get_pages_with_text_for_space(KEY)
    return sorted((row["page_id"], row["full_text"]) for row in rows)


def _indexed(settings: Settings, generations: tuple[int, ...] = (0,)) -> list[tuple[str, str]]:
    """(document, text) per chunk in the shard on disk; every vector belongs to its text.

    All vectors are of one generation, and it is one of ``generations``.
    """
    mgr = IndexManager(settings.embeddings, KEY)
    assert mgr.append_refusal() is None
    records = mgr._metadata
    if records:
        chunks = [record["chunk"] for record in records]
        stored = mgr._index.reconstruct_n(0, len(records))
        assert any(np.array_equal(stored, _Embedder.vectors(chunks, g)) for g in generations)
    return sorted((record["page_id"], record["chunk"].split("\n\n")[-1]) for record in records)


def _kill_at(step: int, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Raise :class:`_Killed` instead of the ``step``-th file swap or database mark."""
    count = 0

    def _killable(real: Callable) -> Callable:
        def _call(*args: object, **kwargs: object) -> object:
            nonlocal count
            count += 1
            if count > step:
                raise _Killed
            return real(*args, **kwargs)

        return _call

    monkeypatch.setattr(shard_files, "_replace", _killable(shard_files._replace))
    for name in ("mark_embedded", "mark_attachment_embedded", "clear_shard_stale"):
        monkeypatch.setattr(db, name, _killable(getattr(db, name)))


def _nothing(db: Database, settings: Settings) -> None:
    pass


def _new(db: Database, settings: Settings) -> None:
    _add(db, 3)
    _add(db, 4)


def _changed(db: Database, settings: Settings) -> None:
    _add(db, 1, "another text")
    _add(db, 3)


def _other_model(db: Database, settings: Settings) -> None:
    settings.embeddings = replace(settings.embeddings, model="model-b")


def _removed(db: Database, settings: Settings) -> None:
    db.prune_pages(KEY, ["0", "1"])


@pytest.mark.parametrize("step", range(12))
@pytest.mark.parametrize(
    ("built", "change", "force"),
    [
        pytest.param(False, _nothing, False, id="first-build"),
        pytest.param(True, _new, False, id="append"),
        pytest.param(True, _changed, False, id="changed-text"),
        pytest.param(True, _other_model, False, id="other-model"),
        pytest.param(True, _nothing, True, id="force"),
        pytest.param(True, _removed, False, id="removed-page"),
    ],
)
def test_a_kill_at_any_step_is_repaired_by_the_next_run(
    db: Database,
    settings: Settings,
    embedder: _Embedder,
    monkeypatch: pytest.MonkeyPatch,
    built: bool,
    change: Callable[[Database, Settings], None],
    force: bool,
    step: int,
) -> None:
    if built:
        _ordinary_run(db, settings)
    change(db, settings)
    # Another model gives other vectors, and so may the same one on other hardware. Equal ones
    # would hide a save that stopped between two files: the old and the new file would match.
    new_vectors = force or change is _other_model
    embedder.generation = int(new_vectors)
    with monkeypatch.context() as patch:
        _kill_at(step, db, patch)
        try:
            if force:
                rebuild_index._process_space(db, KEY, settings, True)
            else:
                _ordinary_run(db, settings)
        except _Killed:
            pass

    _ordinary_run(db, settings)

    # A forced run that is killed early may leave the old vectors: that is what it must repeat.
    generations = (0, 1) if force else (embedder.generation,)
    assert _indexed(settings, generations) == _expected(db)
    assert _planned(db, settings) == []


def test_documents_an_older_release_saved_but_did_not_mark_are_not_added_twice(
    db: Database, settings: Settings, embedder: _Embedder
) -> None:
    """0.1.1 left them as new, with nothing in the database that says otherwise."""
    _ordinary_run(db, settings)
    conn = sqlite3.connect(db.db_path)
    conn.execute(
        "UPDATE pages SET embedding_version = NULL, embedded_text_hash = NULL WHERE id > 1"
    )
    conn.commit()
    conn.close()
    embedder.embedded = 0

    assert rebuild_index._process_space(db, KEY, settings, False) == ("rebuild", 3, 3, 0)
    assert _indexed(settings) == _expected(db)
    assert embedder.embedded == 0


# --- the plan: another model, and the keyword index ---------------------------------------------


def _main(tmp_path: Path, model: str) -> None:
    config = {
        "storage": {"database_path": str(tmp_path / "agent.db")},
        "embeddings": {"model": model, "index_dir": str(tmp_path / "index")},
        "logging": {"level": "INFO", "format": "text", "file": str(tmp_path / "agent.log")},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    rebuild_index.main(["--config", str(path)])


@pytest.fixture
def no_log_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """No open log file in tmp_path, which would block its cleanup on Windows."""
    monkeypatch.setattr(
        "polder_agent_confluence.logging_config.setup_logging", lambda _config: None
    )


def test_another_model_rebuilds_every_shard_without_new_documents(
    db: Database,
    settings: Settings,
    embedder: _Embedder,
    tmp_path: Path,
    private_environ: dict[str, str],
    no_log_file: None,
) -> None:
    _main(tmp_path, "model-a")
    embedder.embedded = 0

    _main(tmp_path, "model-a")
    assert embedder.embedded == 0

    _main(tmp_path, "model-b")
    assert embedder.embedded == 3
    settings.embeddings = replace(settings.embeddings, model="model-b")
    assert _planned(db, settings) == []


def test_a_shard_without_a_model_name_is_left_alone(db: Database, settings: Settings) -> None:
    _ordinary_run(db, settings)
    _, meta_path = _shard_paths(settings.embeddings, KEY)
    text = meta_path.read_text(encoding="utf-8")
    assert '"embedding_model": "model-a", ' in text
    meta_path.write_text(text.replace('"embedding_model": "model-a", ', ""), encoding="utf-8")
    _other_model(db, settings)

    assert _planned(db, settings) == []


def test_an_unchanged_shard_gets_its_keyword_index_without_embedding(
    db: Database, settings: Settings, embedder: _Embedder
) -> None:
    settings.search.hybrid.enabled = False
    _ordinary_run(db, settings)
    path = keyword_path(settings.embeddings, KEY)
    assert not path.exists()
    assert _planned(db, settings) == []
    embedder.embedded = 0

    settings.search.hybrid.enabled = True
    _ordinary_run(db, settings)

    assert path.exists()
    assert embedder.embedded == 0
    assert _planned(db, settings) == []


def test_a_space_0_1_1_left_with_removed_pages_is_repaired(
    db: Database, settings: Settings
) -> None:
    """0.1.1 (embedding version 3) removed pages without a trace, so their chunks stayed (#462)."""
    _ordinary_run(db, settings)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE pages SET embedding_version = 3")
    conn.execute("DELETE FROM pages WHERE page_id = '2'")
    conn.commit()
    conn.close()
    assert ("2", "text of page 2") in _indexed(settings)

    _ordinary_run(db, settings)

    assert _indexed(settings) == [("0", "text of page 0"), ("1", "text of page 1")]
    assert _planned(db, settings) == []


# --- point 3: removed pages -----------------------------------------------------------------------


def test_a_page_removed_after_a_kill_leaves_the_shard(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved but not marked, then gone from the export: no row is left to tell of it."""
    _ordinary_run(db, settings)
    _add(db, 3)
    with monkeypatch.context() as patch:
        _kill_at(4, db, patch)  # one announcement and three file swaps
        with pytest.raises(_Killed):
            _ordinary_run(db, settings)
    assert ("3", "text of page 3") in _indexed(settings)
    db.prune_pages(KEY, ["0", "1", "2"])

    _ordinary_run(db, settings)

    assert _indexed(settings) == _expected(db)


def test_pages_removed_while_the_shard_is_rebuilt_keep_it_stale(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ordinary_run(db, settings)
    db.prune_pages(KEY, ["0", "1"])
    real = IndexManager.save

    def _save(self: IndexManager) -> None:
        real(self)
        db.prune_pages(KEY, ["0"])  # another process, after this one read the pages

    with monkeypatch.context() as patch:
        patch.setattr(IndexManager, "save", _save)
        _ordinary_run(db, settings)

    assert _planned(db, settings) == [KEY]
    _ordinary_run(db, settings)
    assert _indexed(settings) == [("0", "text of page 0")]


def test_a_space_without_a_page_left_gets_an_empty_shard(db: Database, settings: Settings) -> None:
    _ordinary_run(db, settings)
    db.prune_pages(KEY, ["not in the database yet"])
    assert db.get_all_known_spaces() == []

    _ordinary_run(db, settings)

    assert _indexed(settings) == []
    assert _planned(db, settings) == []


def test_a_prune_that_fails_halfway_changes_nothing(db: Database, settings: Settings) -> None:
    _ordinary_run(db, settings)
    db._get_conn().execute(
        "CREATE TRIGGER refuse BEFORE DELETE ON pages BEGIN SELECT RAISE(ABORT, 'no'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        db.prune_pages(KEY, ["0"])
    _add(db, 0)  # commits whatever was still open

    assert db.get_shard_stale(KEY) == 0
    assert len(_expected(db)) == 3


def test_a_database_from_before_the_column_gets_it_once(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE spaces (id INTEGER PRIMARY KEY AUTOINCREMENT, space_key TEXT NOT NULL "
        "UNIQUE, name TEXT, last_synced_at TEXT, source TEXT NOT NULL DEFAULT 'zip')"
    )
    conn.execute("INSERT INTO spaces (space_key) VALUES ('OLD')")
    conn.commit()
    conn.close()

    for _ in range(2):
        database = Database(path)
        database.initialize()
        assert database.get_shard_stale("OLD") == 0
        assert database.get_spaces_needing_embedding(EMBEDDING_VERSION) == []
        database.close()
