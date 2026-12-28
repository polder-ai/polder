"""An interrupted index run followed by an ordinary one gives the index of one whole run (#532).

A kill is simulated at every step that leaves a trace: each file that save() swaps into place and
each row that is marked in the database. A real SQLite database and real FAISS files, a fake
embedder.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from polder_agent_filesystem.cli import rebuild_index
from polder_agent_filesystem.config import EmbeddingsConfig, Settings
from polder_agent_filesystem.rag import index_manager
from polder_agent_filesystem.rag.index_manager import IndexManager
from polder_agent_filesystem.rag.versioning import EMBEDDING_VERSION
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult, ScannedFile
from polder_sdk import shard_files

DOMAIN = "finance"


class _Killed(BaseException):
    """Stands in for SIGKILL: no handler for ordinary errors catches it."""


@pytest.fixture
def settings(tmp_path: Path, bow_embedder, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: bow_embedder)
    result = Settings()
    result.embeddings = EmbeddingsConfig(model="model-a", index_dir=str(tmp_path / "index"))
    return result


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    for i in range(3):
        _add(database, i)
    yield database
    database.close()


def _add(db: Database, i: int, domain: str = DOMAIN) -> int:
    file = ScannedFile("test", f"/srv/share/{i}.txt", f"{i}.txt", "txt", 100, 1000.0)
    file_id = db.insert_file(file, f"hash-{i}")
    db.update_after_parse(file_id, f"text of file {i}", 1, 100, 1000.0, f"hash-{i}")
    result = ClassificationResult(domain=domain, confidence=0.9, input_hash=f"input-{i}")
    db.update_after_classify(file_id, result, 1)
    return file_id


def _change(db: Database, i: int) -> None:
    file_id = db.get_files_index()[f"/srv/share/{i}.txt"]["id"]
    db.update_after_parse(file_id, "another text", 1, 100, 2000.0, "hash-new")


def _planned(db: Database, settings: Settings) -> list[str]:
    """The shards an ordinary run visits, as main() plans them."""
    other = rebuild_index._shards_of_another_model(settings, [DOMAIN])
    return sorted(set(db.get_domains_needing_embedding(EMBEDDING_VERSION)) | set(other))


def _ordinary_run(db: Database, settings: Settings) -> None:
    for domain in _planned(db, settings):
        rebuild_index._process_domain(db, domain, settings, False)


def _expected(db: Database) -> list[tuple[str, str]]:
    rows = db.get_files_with_text_for_domain(DOMAIN)
    return sorted((row["relpath"], row["full_text"]) for row in rows)


def _indexed(settings: Settings, embedder, scales=(1.0,)) -> list[tuple[str, str]]:
    """(file, text) per chunk in the shard on disk; every vector belongs to its text.

    All vectors are the ones ``embedder`` gives now, times one of the ``scales``.
    """
    mgr = IndexManager(settings.embeddings, DOMAIN)
    assert mgr.append_refusal() is None
    if mgr._metadata:
        expected = embedder.embed([record["chunk"] for record in mgr._metadata])
        stored = mgr._index.reconstruct_n(0, len(mgr._metadata))
        assert any(np.allclose(stored, scale * expected, rtol=1e-6) for scale in scales)
    return sorted((r["relpath"], r["chunk"].split("\n\n")[-1]) for r in mgr._metadata)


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
    for name in ("mark_embedded", "finalize_domain_rebuild"):
        monkeypatch.setattr(db, name, _killable(getattr(db, name)))


def _nothing(db: Database, settings: Settings) -> None:
    pass


def _new(db: Database, settings: Settings) -> None:
    _add(db, 3)
    _add(db, 4)


def _changed(db: Database, settings: Settings) -> None:
    _change(db, 1)
    _add(db, 3)


def _deleted(db: Database, settings: Settings) -> None:
    db.mark_missing("test", {"/srv/share/0.txt", "/srv/share/1.txt"})


def _other_model(db: Database, settings: Settings) -> None:
    settings.embeddings = replace(settings.embeddings, model="model-b")


@pytest.mark.parametrize("step", range(12))
@pytest.mark.parametrize(
    ("built", "change", "force"),
    [
        pytest.param(False, _nothing, False, id="first-build"),
        pytest.param(True, _new, False, id="append"),
        pytest.param(True, _changed, False, id="changed-text"),
        pytest.param(True, _deleted, False, id="deleted-file"),
        pytest.param(True, _other_model, False, id="other-model"),
        pytest.param(True, _nothing, True, id="force"),
    ],
)
def test_a_kill_at_any_step_is_repaired_by_the_next_run(
    db: Database,
    settings: Settings,
    bow_embedder,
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
    if new_vectors:
        first = bow_embedder.embed
        monkeypatch.setattr(bow_embedder, "embed", lambda texts, **kw: 2 * first(texts, **kw))
    with monkeypatch.context() as patch:
        _kill_at(step, db, patch)
        try:
            if force:
                rebuild_index._process_domain(db, DOMAIN, settings, True)
            else:
                _ordinary_run(db, settings)
        except _Killed:
            pass

    _ordinary_run(db, settings)

    # A forced run that is killed early may leave the old vectors: that is what it must repeat.
    scales = (1.0, 0.5) if force else (1.0,)
    assert _indexed(settings, bow_embedder, scales) == _expected(db)
    assert _planned(db, settings) == []


def test_a_file_deleted_after_a_kill_leaves_the_shard(
    db: Database, settings: Settings, bow_embedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved but not marked as embedded, then deleted: nothing else would tell of its chunks."""
    _ordinary_run(db, settings)
    _add(db, 3)
    with monkeypatch.context() as patch:
        _kill_at(4, db, patch)  # one announcement and three file swaps
        with pytest.raises(_Killed):
            _ordinary_run(db, settings)
    assert ("3.txt", "text of file 3") in _indexed(settings, bow_embedder)
    db.mark_missing("test", {f"/srv/share/{i}.txt" for i in range(3)})

    _ordinary_run(db, settings)

    assert _indexed(settings, bow_embedder) == _expected(db)


def test_files_an_older_release_saved_but_did_not_mark_are_not_added_twice(
    db: Database, settings: Settings, bow_embedder
) -> None:
    """0.1.1 left them as new, with nothing in the database that says otherwise."""
    _ordinary_run(db, settings)
    db._execute("UPDATE files SET embedding_version = NULL, embedded_text_hash = NULL WHERE id > 1")

    assert rebuild_index._process_domain(db, DOMAIN, settings, False) == ("rebuild", 3, 3, 0)
    assert _indexed(settings, bow_embedder) == _expected(db)


def test_a_shard_without_a_model_name_is_left_alone(db: Database, settings: Settings) -> None:
    _ordinary_run(db, settings)
    _, meta_path = index_manager._shard_paths(settings.embeddings, DOMAIN)
    text = meta_path.read_text(encoding="utf-8")
    assert '"embedding_model": "model-a", ' in text
    meta_path.write_text(text.replace('"embedding_model": "model-a", ', ""), encoding="utf-8")
    _other_model(db, settings)

    assert _planned(db, settings) == []


def test_another_model_rebuilds_the_shard_without_new_files(
    db: Database,
    settings: Settings,
    bow_embedder,
    monkeypatch: pytest.MonkeyPatch,
    private_environ: dict[str, str],
) -> None:
    """Through main(): it used to say "nothing to do" and leave the unreliable shard in place."""
    settings.storage.database_path = str(db.db_path)
    monkeypatch.setattr("polder_agent_filesystem.config.load_config", lambda _path: settings)
    monkeypatch.setattr("polder_agent_filesystem.logging_config.setup_logging", lambda _cfg: None)
    monkeypatch.setattr(
        "polder_agent_filesystem.rag.embedder.get_corpus_embedder", lambda _cfg: bow_embedder
    )
    rebuild_index.main([])
    _other_model(db, settings)

    rebuild_index.main([])

    mgr = IndexManager(settings.embeddings, DOMAIN)
    assert mgr.append_refusal() is None
    assert mgr._embedding_model == "model-b"
    assert mgr.total_vectors == 3
