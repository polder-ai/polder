"""Unit tests for the versioned shard metadata sidecar."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from polder_sdk.metadata import (
    LEGACY_SHARD_METADATA_FORMAT_VERSION,
    SHARD_METADATA_FORMAT_VERSION,
    load_metadata,
    load_shard_metadata,
    peek_embedding_model,
    save_metadata,
    save_shard_metadata,
)

RECORDS = [{"doc_key": "a", "chunk_index": 0, "chunk": "first"}]


def test_shard_round_trip_writes_current_version(tmp_path: Path) -> None:
    path = tmp_path / "shard" / "meta.json"
    save_shard_metadata(RECORDS, path)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {"format_version": SHARD_METADATA_FORMAT_VERSION, "records": RECORDS}
    shard = load_shard_metadata(path)
    assert shard.records == RECORDS
    assert shard.format_version == SHARD_METADATA_FORMAT_VERSION


def test_model_and_digest_round_trip_before_the_records(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    save_shard_metadata(RECORDS, path, embedding_model="model-a", vectors_sha256="ab12")

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert list(payload) == ["format_version", "embedding_model", "vectors_sha256", "records"]
    assert payload["format_version"] == SHARD_METADATA_FORMAT_VERSION
    shard = load_shard_metadata(path)
    assert (shard.embedding_model, shard.vectors_sha256) == ("model-a", "ab12")
    assert load_metadata(path) == RECORDS


@pytest.mark.parametrize("value", [None, "", 7, ["model-a"]])
def test_a_model_or_digest_that_is_no_text_counts_as_absent(tmp_path: Path, value: object) -> None:
    path = tmp_path / "meta.json"
    payload = {"format_version": 3, "embedding_model": value, "vectors_sha256": value}
    path.write_text(json.dumps({**payload, "records": RECORDS}), encoding="utf-8")

    shard = load_shard_metadata(path)
    assert (shard.embedding_model, shard.vectors_sha256) == (None, None)
    assert shard.records == RECORDS


def test_explicit_format_version_is_stamped(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    save_shard_metadata(RECORDS, path, format_version=2)
    assert load_shard_metadata(path).format_version == 2


def test_bare_list_reads_as_legacy_format(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    save_metadata(RECORDS, path)

    assert json.loads(path.read_text(encoding="utf-8")) == RECORDS
    shard = load_shard_metadata(path)
    assert shard.format_version == LEGACY_SHARD_METADATA_FORMAT_VERSION
    assert shard.records == RECORDS


def test_load_metadata_is_format_agnostic(tmp_path: Path) -> None:
    save_metadata(RECORDS, tmp_path / "legacy.json")
    save_shard_metadata(RECORDS, tmp_path / "envelope.json")
    assert load_metadata(tmp_path / "legacy.json") == RECORDS
    assert load_metadata(tmp_path / "envelope.json") == RECORDS


def test_missing_file_yields_empty_current_format(tmp_path: Path) -> None:
    shard = load_shard_metadata(tmp_path / "absent.json")
    assert shard.records == []
    assert shard.format_version == SHARD_METADATA_FORMAT_VERSION


@pytest.mark.parametrize(
    "payload", [{"records": []}, {"format_version": 3}, {"format_version": "3", "records": []}, 42]
)
def test_unrecognized_payload_raises(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "meta.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="unrecognized metadata sidecar format"):
        load_shard_metadata(path)


def test_invalid_json_raises(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        load_shard_metadata(path)


def test_numpy_values_are_serialized(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    record = {"i": np.int64(3), "f": np.float32(0.5), "v": np.array([1, 2])}
    save_shard_metadata([record], path)
    assert load_metadata(path) == [{"i": 3, "f": 0.5, "v": [1, 2]}]


def test_unsupported_values_still_raise(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        save_metadata([{"x": object()}], tmp_path / "meta.json")


def test_a_pkl_file_next_to_the_sidecar_is_never_read(tmp_path: Path) -> None:
    """Only JSON is loaded: a .pkl file is neither deserialized nor removed."""
    pkl = tmp_path / "meta.pkl"
    pkl.write_bytes(b"not a sidecar")

    shard = load_shard_metadata(tmp_path / "meta.json")
    assert shard.records == []
    assert shard.format_version == SHARD_METADATA_FORMAT_VERSION
    assert pkl.read_bytes() == b"not a sidecar"
    assert not (tmp_path / "meta.json").exists()


# --- peek_embedding_model -------------------------------------------------------------------


def test_peek_reads_the_model_from_the_head_of_a_sidecar_that_is_cut_off(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    records = [{"chunk": 'text with "records" in it ' * 500, "chunk_index": i} for i in range(3)]
    save_shard_metadata(records, path, embedding_model='org/"records", b', vectors_sha256="ab")
    # Only the head counts: a reader of the whole file would fail on this.
    path.write_bytes(path.read_bytes()[:6000])

    assert peek_embedding_model(path) == 'org/"records", b'


def test_peek_knows_nothing_without_a_recorded_model(tmp_path: Path) -> None:
    path = tmp_path / "meta.json"
    assert peek_embedding_model(path) is None  # no file

    save_shard_metadata(RECORDS, path)  # written before the model was recorded
    assert peek_embedding_model(path) is None

    save_metadata(RECORDS, path)  # format 1, a bare list
    assert peek_embedding_model(path) is None

    for content in (b"", b"{ not json", b"\xff\xfe\x00", b'{"embedding_model": 3, "records": []}'):
        path.write_bytes(content)
        assert peek_embedding_model(path) is None
