"""Acceptance tests for the reconstruct-based shard rebuild.

Everything here runs against a real ``faiss.IndexFlatIP`` but a fake, counting
embedder, so the tests prove the actual FAISS behaviour without loading bge-m3
and without touching a single byte under ``data/`` or ``exports/``.

The four acceptance criteria each have a test:

1. bit-identical reuse      — test_unchanged_issue_keeps_bit_identical_vectors
2. search equivalence       — test_search_is_identical_after_a_no_op_rebuild
3. only changed docs embed  — test_only_the_changed_issue_is_embedded
4. safe fallback            — test_fallback_* (six separate paths)
"""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import faiss
import numpy as np
import pytest

from polder_agent_jira.cli import rebuild_index
from polder_agent_jira.config import EmbeddingsConfig
from polder_agent_jira.rag import embedder as embedder_module
from polder_agent_jira.rag.index_manager import IndexManager, _shard_paths
from polder_sdk.metadata import SHARD_METADATA_FORMAT_VERSION


class _CountingFakeModel:
    """Deterministic stand-in for SentenceTransformer that counts its work.

    The vector is derived from a stable digest of the text (not Python's
    randomized ``hash``), so "the same text yields the same vector" holds
    across processes — exactly the property vector reuse relies on.
    """

    def __init__(self, dim: int = 8):
        self._dim = dim
        self.embedded_texts: list[str] = []
        self.encode_calls = 0

    def get_sentence_embedding_dimension(self) -> int:
        return self._dim

    def reset(self) -> None:
        self.embedded_texts = []
        self.encode_calls = 0

    def encode(self, texts, **kwargs):
        self.encode_calls += 1
        self.embedded_texts.extend(texts)
        out = np.zeros((len(texts), self._dim), dtype="float32")
        for i, text in enumerate(texts):
            digest = hashlib.blake2b(text.encode("utf-8"), digest_size=self._dim).digest()
            out[i] = np.frombuffer(digest, dtype=np.uint8).astype("float32")
            norm = np.linalg.norm(out[i])
            if norm > 0:
                out[i] /= norm
        return out


@pytest.fixture
def model(monkeypatch):
    fake = _CountingFakeModel(dim=8)
    monkeypatch.setattr(embedder_module, "_shared_models", {})
    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (fake, "cpu"))
    return fake


@pytest.fixture
def tmp_config(tmp_path):
    return EmbeddingsConfig(
        model="fake-bge-m3",
        device="cpu",
        max_seq_length=128,
        batch_size=4,
        chunk_max_chars=500,
        chunk_overlap_chars=0,
        index_dir=str(tmp_path),
        index_prefix="jira",
    )


def _issue(issue_key: str, text: str, summary: str = "An issue") -> dict:
    """One issue document — identified by its issue key."""
    return {
        "issue_key": issue_key,
        "summary": summary,
        "text": text,
        "metadata": {
            "project_key": "PROJ",
            "issue_key": issue_key,
            "status": "Open",
            "updated": "2026-08-01",
        },
    }


def _mgr(config) -> IndexManager:
    return IndexManager(config, project_key="PROJ")


def _vectors_by_chunk(mgr: IndexManager) -> dict[str, np.ndarray]:
    """Reconstruct every vector in a shard, keyed on the chunk text it belongs to."""
    mgr._ensure_loaded()
    return {
        record["chunk"]: mgr._index.reconstruct(row) for row, record in enumerate(mgr._metadata)
    }


def _corpus(n: int) -> list[dict]:
    return [
        _issue(f"PROJ-{100 + i}", f"first paragraph of issue {i}\n\nsecond paragraph of issue {i}")
        for i in range(n)
    ]


# --- acceptance 1: bit-identical reuse -------------------------------------


def test_unchanged_issue_keeps_bit_identical_vectors(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(
        [
            _issue("PROJ-1", "alpha one\n\nalpha two"),
            _issue("PROJ-2", "bravo one"),
        ]
    )
    first.save()
    before = _vectors_by_chunk(first)

    second = _mgr(tmp_config)
    second.rebuild_from(
        [
            _issue("PROJ-1", "alpha one\n\nalpha two"),  # unchanged
            _issue("PROJ-2", "bravo is completely rewritten"),  # changed
        ]
    )
    after = _vectors_by_chunk(second)

    unchanged = [text for text in before if "alpha" in text]
    assert len(unchanged) == 2
    for text in unchanged:
        # tobytes(): byte-for-byte, not "close enough".
        assert after[text].tobytes() == before[text].tobytes()
    assert second.last_rebuild_stats.reused == 2
    assert second.last_rebuild_stats.embedded == 1


def test_reused_vectors_survive_a_save_reload_roundtrip(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(5))
    first.save()
    before = _vectors_by_chunk(first)

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(5))
    second.save()

    reloaded = _vectors_by_chunk(_mgr(tmp_config))
    assert set(reloaded) == set(before)
    for text, vector in before.items():
        assert reloaded[text].tobytes() == vector.tobytes()


# --- acceptance 2: search equivalence --------------------------------------


def test_search_is_identical_after_a_no_op_rebuild(tmp_config, model):
    docs = _corpus(20)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()

    query = first.embedder.embed(["a question about issue 7"])
    before_scores, before_ids = first._index.search(query, 10)
    before_chunks = [first._metadata[i]["chunk"] for i in before_ids[0]]

    second = _mgr(tmp_config)
    second.rebuild_from(docs)  # nothing changed
    second.save()

    after_scores, after_ids = second._index.search(query, 10)
    after_chunks = [second._metadata[i]["chunk"] for i in after_ids[0]]

    assert second.last_rebuild_stats.embedded == 0
    assert np.array_equal(before_ids, after_ids)
    assert before_scores.tobytes() == after_scores.tobytes()
    assert before_chunks == after_chunks


# --- acceptance 3: only changed documents are embedded ---------------------


def test_only_the_changed_issue_is_embedded(tmp_config, model):
    docs = _corpus(50)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()
    assert first.last_rebuild_stats.embedded == 100

    model.reset()
    changed = list(docs)
    changed[7] = _issue("PROJ-107", "entirely new first paragraph\n\nand a new second one")

    second = _mgr(tmp_config)
    second.rebuild_from(changed)

    assert second.last_rebuild_stats.reused == 98
    assert second.last_rebuild_stats.embedded == 2
    assert len(model.embedded_texts) == 2
    assert all("entirely new" in t or "new second" in t for t in model.embedded_texts)
    assert second.total_vectors == 100


def test_a_pure_no_op_rebuild_embeds_nothing_at_all(tmp_config, model):
    docs = _corpus(30)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from(docs)

    assert model.encode_calls == 0
    assert model.embedded_texts == []
    assert second.last_rebuild_stats.reused == 60
    assert second.last_rebuild_stats.embedded == 0


def test_a_changed_summary_re_embeds_the_whole_issue(tmp_config, model):
    """The summary is part of every chunk prefix, so it invalidates them all."""
    docs = [_issue("PROJ-1", "one\n\ntwo", summary="Old subject")]
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from([_issue("PROJ-1", "one\n\ntwo", summary="New subject")])

    assert second.last_rebuild_stats.reused == 0
    assert second.last_rebuild_stats.embedded == 2


# --- acceptance 4: safe fallbacks ------------------------------------------


def test_fallback_when_no_shard_exists_yet(tmp_config, model, caplog):
    mgr = _mgr(tmp_config)
    with caplog.at_level("INFO"):
        mgr.rebuild_from(_corpus(3))
    assert mgr.last_rebuild_stats.reused == 0
    assert mgr.last_rebuild_stats.embedded == 6
    assert "previous shard is empty" in mgr.last_rebuild_stats.fallback_reason
    assert any("No vector reuse possible" in r.getMessage() for r in caplog.records)


def test_fallback_when_the_faiss_file_is_corrupt(tmp_config, model, caplog):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    index_path, _ = _shard_paths(tmp_config, "PROJ")
    index_path.write_bytes(b"this is not a faiss index")

    model.reset()
    with caplog.at_level("WARNING"):
        second = _mgr(tmp_config)
        second.rebuild_from(_corpus(4))

    assert second.last_rebuild_stats.reused == 0
    assert second.last_rebuild_stats.embedded == 8
    assert "unreadable" in second.last_rebuild_stats.fallback_reason
    assert any("unreadable" in r.getMessage() for r in caplog.records)
    # The shard it produced is still correct and searchable.
    second.save()
    assert _mgr(tmp_config).total_vectors == 8


def test_fallback_when_the_sidecar_is_corrupt(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    meta_path.write_text("{ this is not valid json", encoding="utf-8")

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.embedded == 8
    assert "unreadable" in second.last_rebuild_stats.fallback_reason


def test_fallback_when_the_record_count_does_not_match_the_index(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload["records"] = payload["records"][:3]
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.reused == 0
    assert "out of sync" in second.last_rebuild_stats.fallback_reason


def test_fallback_on_dimension_mismatch(tmp_config, model, monkeypatch):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    wider = _CountingFakeModel(dim=16)
    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (wider, "cpu"))

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.reused == 0
    assert second.last_rebuild_stats.embedded == 8
    assert "dimension mismatch" in second.last_rebuild_stats.fallback_reason
    assert second._index.d == 16
    second.save()
    reloaded = _mgr(tmp_config)
    assert reloaded.total_vectors == 8
    assert reloaded._index.d == 16


def test_fallback_when_no_record_can_be_attributed(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    # Strip every attribution field: no issue_key, no doc_key.
    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload["records"] = [
        {k: v for k, v in r.items() if k not in ("issue_key", "doc_key")}
        for r in payload["records"]
    ]
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.reused == 0
    assert second.last_rebuild_stats.embedded == 8
    assert "could be attributed to a document" in second.last_rebuild_stats.fallback_reason
    second.save()
    assert _mgr(tmp_config).total_vectors == 8


def test_fallback_on_an_unknown_future_sidecar_format(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload["format_version"] = SHARD_METADATA_FORMAT_VERSION + 7
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.reused == 0
    assert "unknown sidecar format version" in second.last_rebuild_stats.fallback_reason


def test_one_unattributable_record_only_costs_that_document(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(4))
    first.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    for record in payload["records"]:
        if record["issue_key"] == "PROJ-101":
            record.pop("issue_key", None)
            record.pop("doc_key", None)
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))
    assert second.last_rebuild_stats.reused == 6  # 3 intact issues
    assert second.last_rebuild_stats.embedded == 2  # PROJ-101 re-embedded
    assert second.last_rebuild_stats.unattributed_records == 2


# --- chunk-count changes, deletions, additions -----------------------------


def test_an_issue_that_lost_a_chunk_keeps_its_surviving_vectors(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from([_issue("PROJ-1", "paragraph one\n\nparagraph two\n\nparagraph three")])
    first.save()
    before = _vectors_by_chunk(first)

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from([_issue("PROJ-1", "paragraph one\n\nparagraph three")])

    assert second.last_rebuild_stats.reused == 2
    # 'paragraph three' shifted from chunk_index 2 to 1 but its text is identical,
    # so it is still reused — matching is on text, not position.
    assert second.last_rebuild_stats.embedded == 0
    assert model.embedded_texts == []
    after = _vectors_by_chunk(second)
    assert second.total_vectors == 2
    for text in after:
        assert after[text].tobytes() == before[text].tobytes()


def test_an_issue_that_gained_a_chunk_only_embeds_the_new_one(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from([_issue("PROJ-1", "paragraph one\n\nparagraph two")])
    first.save()

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from([_issue("PROJ-1", "paragraph one\n\nparagraph two\n\nparagraph three")])

    assert second.last_rebuild_stats.reused == 2
    assert second.last_rebuild_stats.embedded == 1
    assert len(model.embedded_texts) == 1
    assert "paragraph three" in model.embedded_texts[0]
    assert second.total_vectors == 3


def test_a_deleted_issue_leaves_the_shard_without_costing_an_embed(tmp_config, model):
    docs = _corpus(5)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from(docs[:4])  # PROJ-104 deleted

    assert second.last_rebuild_stats.reused == 8
    assert second.last_rebuild_stats.embedded == 0
    assert model.embedded_texts == []
    assert second.total_vectors == 8
    assert all(r["issue_key"] != "PROJ-104" for r in second._metadata)


def test_a_moved_issue_is_re_embedded_not_silently_reused(tmp_config, model):
    """Same body, different issue key: the doc_key changed, so no reuse."""
    first = _mgr(tmp_config)
    first.rebuild_from([_issue("PROJ-1", "identical content")])
    first.save()

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from([_issue("PROJ-2", "identical content")])

    assert second.last_rebuild_stats.reused == 0
    assert second.last_rebuild_stats.embedded == 1


# --- doc_key + sidecar format ----------------------------------------------


def test_saved_records_carry_doc_key_chunk_index_and_format_version(tmp_config, model):
    mgr = _mgr(tmp_config)
    mgr.rebuild_from([_issue("PROJ-42", "one\n\ntwo")])
    mgr.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    assert payload["format_version"] == SHARD_METADATA_FORMAT_VERSION
    assert [r["chunk_index"] for r in payload["records"]] == [0, 1]
    assert all(r["doc_key"] == "issue:PROJ-42" for r in payload["records"])


def test_underscore_keys_are_still_never_persisted(tmp_config, model):
    doc = _issue("PROJ-1", "text with an attachment")
    doc["_images_by_name"] = {
        "x.png": {
            "media_id": "a" * 64,
            "file_name": "x.png",
            "mime": "image/png",
            "caption": "",
            "width": 1,
            "height": 1,
        }
    }
    doc["metadata"]["_build_hint"] = "never persist"

    mgr = _mgr(tmp_config)
    mgr.rebuild_from([doc])
    mgr.save()

    _, meta_path = _shard_paths(tmp_config, "PROJ")
    raw = meta_path.read_text(encoding="utf-8")
    assert "_images_by_name" not in raw
    assert "_build_hint" not in raw
    assert '"images"' in raw


def _write_legacy_sidecar(tmp_config) -> Path:
    """Rewrite a freshly saved sidecar as a format-1 bare list without doc_key."""
    _, meta_path = _shard_paths(tmp_config, "PROJ")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    legacy = [{k: v for k, v in r.items() if k != "doc_key"} for r in payload["records"]]
    meta_path.write_text(json.dumps(legacy), encoding="utf-8")
    return meta_path


def test_a_legacy_format_1_sidecar_still_allows_full_reuse(tmp_config, model):
    docs = _corpus(4)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()
    _write_legacy_sidecar(tmp_config)

    model.reset()
    second = _mgr(tmp_config)
    second.rebuild_from(docs)

    assert second.last_rebuild_stats.reused == 8
    assert second.last_rebuild_stats.embedded == 0
    assert model.embedded_texts == []


def test_migrate_metadata_format_enriches_in_place_without_embedding(tmp_config, model):
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(3))
    first.save()
    index_path, meta_path = _shard_paths(tmp_config, "PROJ")
    _write_legacy_sidecar(tmp_config)
    index_bytes = index_path.read_bytes()

    model.reset()
    changed, message = _mgr(tmp_config).migrate_metadata_format()

    assert changed is True
    assert "6/6 records attributed" in message
    assert model.encode_calls == 0
    # The FAISS index is never rewritten by a metadata migration.
    assert index_path.read_bytes() == index_bytes

    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    assert payload["format_version"] == SHARD_METADATA_FORMAT_VERSION
    assert all(r["doc_key"].startswith("issue:PROJ-") for r in payload["records"])


def test_migrate_metadata_format_is_idempotent(tmp_config, model):
    mgr = _mgr(tmp_config)
    mgr.rebuild_from(_corpus(2))
    mgr.save()

    changed, message = _mgr(tmp_config).migrate_metadata_format()
    assert changed is False
    assert f"already in format {SHARD_METADATA_FORMAT_VERSION}" in message


def test_migrate_metadata_format_reports_unattributable_records(tmp_config, model):
    mgr = _mgr(tmp_config)
    mgr.rebuild_from(_corpus(2))
    mgr.save()
    _, meta_path = _shard_paths(tmp_config, "PROJ")
    legacy = [
        {k: v for k, v in r.items() if k not in ("issue_key", "doc_key")}
        for r in json.loads(meta_path.read_text(encoding="utf-8"))["records"]
    ]
    meta_path.write_text(json.dumps(legacy), encoding="utf-8")

    changed, message = _mgr(tmp_config).migrate_metadata_format()
    assert changed is True
    assert "0/4 records attributed" in message


def test_migrate_metadata_format_without_a_sidecar_is_a_no_op(tmp_config, model):
    changed, message = _mgr(tmp_config).migrate_metadata_format()
    assert changed is False
    assert "no metadata sidecar" in message


class _Settings:
    """Minimal stand-in for the agent Settings object."""

    def __init__(self, embeddings):
        self.embeddings = embeddings


def _write_legacy_sidecar_for(tmp_config, project_key: str) -> None:
    _, meta_path = _shard_paths(tmp_config, project_key)
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_path.write_text(
        json.dumps(
            [{k: v for k, v in r.items() if k != "doc_key"} for r in payload["records"]],
        ),
        encoding="utf-8",
    )


def test_cli_migration_finds_and_upgrades_every_sidecar_on_disk(tmp_config, model):
    for project_key in ("OPS", "PROJ"):
        mgr = IndexManager(tmp_config, project_key=project_key)
        mgr.rebuild_from(_corpus(2))
        mgr.save()
        _write_legacy_sidecar_for(tmp_config, project_key)

    settings = _Settings(tmp_config)
    assert rebuild_index._known_projects_from_disk(settings) == ["OPS", "PROJ"]

    model.reset()
    rebuild_index._migrate_metadata(settings, ["OPS", "PROJ"])
    assert model.encode_calls == 0

    for project_key in ("OPS", "PROJ"):
        _, meta_path = _shard_paths(tmp_config, project_key)
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        assert payload["format_version"] == SHARD_METADATA_FORMAT_VERSION
        assert all(r["doc_key"].startswith("issue:PROJ-") for r in payload["records"])


# --- the win is visible in the log -------------------------------------------


def test_rebuild_logs_the_reuse_split(tmp_config, model, caplog):
    docs = _corpus(3)
    first = _mgr(tmp_config)
    first.rebuild_from(docs)
    first.save()

    changed = list(docs)
    changed[0] = _issue("PROJ-100", "different text here")

    with caplog.at_level("INFO"):
        second = _mgr(tmp_config)
        second.rebuild_from(changed)

    assert any("4 reused / 1 newly embedded" in r.getMessage() for r in caplog.records)
    assert second.last_rebuild_stats.as_log_fragment() == "4 reused / 1 newly embedded"


def test_incremental_append_reports_zero_reuse(tmp_config, model):
    mgr = _mgr(tmp_config)
    mgr.add_documents_incremental(_corpus(2))
    assert mgr.last_rebuild_stats.reused == 0
    assert mgr.last_rebuild_stats.embedded == 4


# --- the shard on disk is never touched before save() ----------------------


def test_rebuild_reads_the_old_shard_without_modifying_it(tmp_config, model):
    """Regression guard: rebuild_from used to unlink the shard up front, which
    both destroyed the reuse source and lost the shard on a mid-run crash."""
    first = _mgr(tmp_config)
    first.rebuild_from(_corpus(3))
    first.save()
    index_path, meta_path = _shard_paths(tmp_config, "PROJ")
    index_bytes = index_path.read_bytes()
    meta_bytes = meta_path.read_bytes()

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(4))  # deliberately no save() — simulated crash

    assert index_path.read_bytes() == index_bytes
    assert meta_path.read_bytes() == meta_bytes
    assert faiss.read_index(str(index_path)).ntotal == 6


# --- the model of the shard, and pairs that do not match (#506, #507) --------


def _other_model(config: EmbeddingsConfig) -> EmbeddingsConfig:
    """The same settings with another model; the fake makes vectors of the same dimension."""
    return replace(config, model="another-model")


def _saved(config: EmbeddingsConfig, documents: list[dict]) -> IndexManager:
    mgr = _mgr(config)
    mgr.rebuild_from(documents)
    mgr.save()
    return mgr


def _sidecar(config: EmbeddingsConfig) -> dict:
    return json.loads(_shard_paths(config, "PROJ")[1].read_text(encoding="utf-8"))


def _edit_sidecar(config: EmbeddingsConfig, **changes: object) -> None:
    """Change keys of the envelope; None removes the key."""
    payload = {**_sidecar(config), **changes}
    payload = {key: value for key, value in payload.items() if value is not None}
    _shard_paths(config, "PROJ")[1].write_text(json.dumps(payload), encoding="utf-8")


def test_vectors_of_another_model_are_never_reused(tmp_config, model):
    _saved(tmp_config, _corpus(3))
    assert _sidecar(tmp_config)["embedding_model"] == "fake-bge-m3"

    second = _saved(_other_model(tmp_config), _corpus(3))

    assert (second.last_rebuild_stats.reused, second.last_rebuild_stats.embedded) == (0, 6)
    assert "another-model" in second.last_rebuild_stats.fallback_reason
    assert _sidecar(tmp_config)["embedding_model"] == "another-model"


def test_a_shard_without_a_model_name_is_reused_and_gets_one(tmp_config, model):
    """A shard of an older release: trusted once, protected from the next save on."""
    _saved(tmp_config, _corpus(3))
    _edit_sidecar(tmp_config, embedding_model=None, vectors_sha256=None)

    second = _saved(tmp_config, _corpus(3))
    assert (second.last_rebuild_stats.reused, second.last_rebuild_stats.embedded) == (6, 0)
    assert _sidecar(tmp_config)["embedding_model"] == "fake-bge-m3"

    third = _saved(_other_model(tmp_config), _corpus(3))
    assert third.last_rebuild_stats.embedded == 6


@pytest.mark.parametrize("broken_sidecar", [False, True])
def test_a_rebuild_without_reuse_embeds_every_chunk(tmp_config, model, broken_sidecar):
    _saved(tmp_config, _corpus(3))
    if broken_sidecar:
        _shard_paths(tmp_config, "PROJ")[1].write_text("{ not json", encoding="utf-8")

    second = _mgr(tmp_config)
    second.rebuild_from(_corpus(3), reuse=False)

    assert (second.last_rebuild_stats.reused, second.last_rebuild_stats.embedded) == (0, 6)
    assert "forced" in second.last_rebuild_stats.fallback_reason


def test_append_is_allowed_to_a_new_a_matching_and_an_unnamed_shard(tmp_config, model):
    new = _mgr(tmp_config)
    assert new.append_refusal() is None
    assert new._embedder is None  # answering this loads no model

    _saved(tmp_config, _corpus(2))
    assert _mgr(tmp_config).append_refusal() is None
    _edit_sidecar(tmp_config, embedding_model=None)
    assert _mgr(tmp_config).append_refusal() is None


def test_append_is_refused_to_another_model_and_to_a_broken_pair(tmp_config, model):
    _saved(tmp_config, _corpus(2))
    _, meta_path = _shard_paths(tmp_config, "PROJ")

    refusal = _mgr(_other_model(tmp_config)).append_refusal()
    assert refusal is not None
    assert "fake-bge-m3" in refusal
    assert "another-model" in refusal

    meta_path.write_text("{ not json", encoding="utf-8")
    assert "unreadable" in (_mgr(tmp_config).append_refusal() or "")

    meta_path.unlink()
    mgr = _mgr(tmp_config)
    assert "no metadata file" in (mgr.append_refusal() or "")
    # Not half loaded: asking again gives the same answer.
    assert "no metadata file" in (mgr.append_refusal() or "")


def test_an_append_without_asking_keeps_the_old_model_name(tmp_config, model):
    """The mix stays visible: the shard is not relabeled with the configured model."""
    _saved(tmp_config, _corpus(2))
    mgr = _mgr(_other_model(tmp_config))
    mgr.add_documents_incremental(_corpus(3)[2:])
    mgr.save()

    assert _sidecar(tmp_config)["embedding_model"] == "fake-bge-m3"


def test_a_crash_between_the_two_swaps_never_keeps_old_vectors_for_new_texts(tmp_config, model):
    """Same number of chunks before and after, so a count check cannot see it."""
    index_path, _ = _shard_paths(tmp_config, "PROJ")
    changed = [
        _issue(f"PROJ-{100 + i}", f"new first paragraph {i}\n\nnew second paragraph {i}")
        for i in range(3)
    ]
    _saved(tmp_config, _corpus(3))
    old_index = index_path.read_bytes()
    _saved(tmp_config, changed)
    index_path.write_bytes(old_index)  # the new sidecar was swapped in, the new index was not

    _saved(tmp_config, changed)

    vectors = _vectors_by_chunk(_mgr(tmp_config))
    assert len(vectors) == 6
    for text, vector in vectors.items():
        assert vector.tobytes() == model.encode([text])[0].tobytes()


def test_migrate_metadata_format_keeps_the_model_and_the_digest(tmp_config, model):
    _saved(tmp_config, _corpus(2))
    before = _sidecar(tmp_config)
    _edit_sidecar(tmp_config, format_version=2)

    changed, _message = _mgr(_other_model(tmp_config)).migrate_metadata_format()

    assert changed is True
    after = _sidecar(tmp_config)
    assert after["format_version"] == SHARD_METADATA_FORMAT_VERSION
    assert after["embedding_model"] == before["embedding_model"]
    assert after["vectors_sha256"] == before["vectors_sha256"]
    assert _mgr(tmp_config).total_vectors == 4


@pytest.mark.parametrize("failing", ["faiss_io.write_index", "save_shard_metadata"])
def test_a_failed_save_leaves_the_previous_shard_untouched(tmp_config, model, monkeypatch, failing):
    _saved(tmp_config, _corpus(2))
    index_path, meta_path = _shard_paths(tmp_config, "PROJ")
    before = index_path.read_bytes(), meta_path.read_bytes()

    def _boom(_data: object, path: Path, **_kwargs: object) -> None:
        path.write_bytes(b"cut off")
        raise OSError("disk full")

    monkeypatch.setattr(f"polder_agent_jira.rag.index_manager.{failing}", _boom)
    mgr = _mgr(tmp_config)
    mgr.rebuild_from(_corpus(3))
    with pytest.raises(OSError, match="disk full"):
        mgr.save()

    assert (index_path.read_bytes(), meta_path.read_bytes()) == before
    assert not list(index_path.parent.glob("*.tmp"))
