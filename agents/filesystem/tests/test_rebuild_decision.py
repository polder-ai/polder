"""When an ordinary run appends to a domain shard and when it rebuilds it (#506).

Appending is only right when the shard was made by the configured model and its two files belong
together. A real SQLite database and real FAISS files, a fake embedder.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from polder_agent_filesystem.cli import rebuild_index
from polder_agent_filesystem.config import EmbeddingsConfig, Settings
from polder_agent_filesystem.rag import index_manager
from polder_agent_filesystem.rag.index_manager import _shard_paths
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult, ScannedFile

DOMAIN = "finance"


@pytest.fixture
def settings(tmp_path: Path, bow_embedder, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: bow_embedder)
    result = Settings()
    result.embeddings = EmbeddingsConfig(model="model-a", index_dir=str(tmp_path / "index"))
    return result


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    for i in range(3):
        _add(database, i)
    yield database
    database.close()


def _add(db: Database, i: int) -> None:
    file = ScannedFile("test", f"/srv/share/{i}.txt", f"{i}.txt", "txt", 100, 1000.0)
    file_id = db.insert_file(file, f"hash-{i}")
    db.update_after_parse(file_id, f"text of file {i}", 1, 100, 1000.0, f"hash-{i}")
    result = ClassificationResult(domain=DOMAIN, confidence=0.9, input_hash=f"input-{i}")
    db.update_after_classify(file_id, result, 1)


def _run(db: Database, settings: Settings, *, force: bool = False) -> tuple[str, int, int, int]:
    """(label, vectors, reused, embedded) of one run over the shard."""
    return rebuild_index._process_domain(db, DOMAIN, settings, force)


def test_a_new_file_is_appended(db, settings):
    assert _run(db, settings) == ("incremental", 3, 0, 3)
    _add(db, 3)

    assert _run(db, settings) == ("incremental", 4, 0, 1)


def test_a_new_file_never_joins_vectors_of_another_model(db, settings):
    _run(db, settings)
    _add(db, 3)
    settings.embeddings = replace(settings.embeddings, model="model-b")

    assert _run(db, settings) == ("rebuild", 4, 0, 4)


def test_a_named_shard_of_another_model_is_rebuilt_without_new_files(db, settings):
    _run(db, settings)
    settings.embeddings = replace(settings.embeddings, model="model-b")

    assert _run(db, settings) == ("rebuild", 3, 0, 3)
    assert _run(db, settings)[0] == "skip"


def test_force_embeds_every_chunk(db, settings):
    _run(db, settings)

    assert _run(db, settings, force=True) == ("rebuild", 3, 0, 3)


def test_a_missing_sidecar_does_not_drop_the_other_files(db, settings):
    _run(db, settings)
    _, meta_path = _shard_paths(settings.embeddings, DOMAIN)
    meta_path.unlink()
    _add(db, 3)

    assert _run(db, settings) == ("rebuild", 4, 0, 4)
    records = json.loads(meta_path.read_text(encoding="utf-8"))["records"]
    assert sorted(record["relpath"] for record in records) == [f"{i}.txt" for i in range(4)]
