"""When an ordinary run appends to a shard and when it rebuilds it (#506, #508).

Appending is only right for documents that are not in the shard yet, and only when the shard was
made by the configured model. A real SQLite database and real FAISS files, a counting fake embedder.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from polder_agent_jira.cli import rebuild_index
from polder_agent_jira.config import EmbeddingsConfig, Settings
from polder_agent_jira.rag import index_manager
from polder_agent_jira.rag.index_manager import _shard_paths
from polder_agent_jira.storage import versioning
from polder_agent_jira.storage.database import Database


class _Embedder:
    dimension = 8

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        rows = [hashlib.blake2b(t.encode("utf-8"), digest_size=8).digest() for t in texts]
        return np.array([list(row) for row in rows], dtype="float32")


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: _Embedder())
    result = Settings()
    result.embeddings = EmbeddingsConfig(model="model-a", index_dir=str(tmp_path / "index"))
    return result


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    database.upsert_project("PROJ")
    for i in range(3):
        _add(database, i)
    yield database
    database.close()


def _add(db: Database, i: int) -> None:
    db.upsert_issue("PROJ", f"PROJ-{i}", "Subject", f"text of issue {i}", 1)


def _run(db: Database, settings: Settings, *, force: bool = False) -> tuple[str, int, int, int]:
    """(label, vectors, reused, embedded) of one run over the shard."""
    return rebuild_index._process_project(db, "PROJ", settings, force)


def _documents(settings: Settings) -> list[str]:
    _, meta_path = _shard_paths(settings.embeddings, "PROJ")
    records = json.loads(meta_path.read_text(encoding="utf-8"))["records"]
    return sorted(record["issue_key"] for record in records)


def test_a_higher_embedding_version_rebuilds_instead_of_appending(db, settings, monkeypatch):
    assert _run(db, settings) == ("incremental", 3, 0, 3)
    monkeypatch.setattr(versioning, "EMBEDDING_VERSION", versioning.EMBEDDING_VERSION + 1)

    assert _run(db, settings) == ("rebuild", 3, 3, 0)
    assert _run(db, settings)[0] == "skip"


def test_a_new_document_is_appended(db, settings):
    _run(db, settings)
    _add(db, 3)

    assert _run(db, settings) == ("incremental", 4, 0, 1)


def test_a_new_document_never_joins_vectors_of_another_model(db, settings):
    _run(db, settings)
    _add(db, 3)
    settings.embeddings = replace(settings.embeddings, model="model-b")

    assert _run(db, settings) == ("rebuild", 4, 0, 4)


def test_a_named_shard_of_another_model_is_rebuilt_without_new_documents(db, settings):
    _run(db, settings)
    settings.embeddings = replace(settings.embeddings, model="model-b")

    assert _run(db, settings) == ("rebuild", 3, 0, 3)
    assert _run(db, settings)[0] == "skip"


def test_force_embeds_every_chunk(db, settings):
    _run(db, settings)

    assert _run(db, settings, force=True) == ("rebuild", 3, 0, 3)


def test_a_missing_sidecar_does_not_drop_the_other_documents(db, settings):
    _run(db, settings)
    _shard_paths(settings.embeddings, "PROJ")[1].unlink()
    _add(db, 3)

    assert _run(db, settings) == ("rebuild", 4, 0, 4)
    assert _documents(settings) == [f"PROJ-{i}" for i in range(4)]
