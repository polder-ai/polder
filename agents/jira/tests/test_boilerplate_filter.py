"""Tests for the query-time corpus dedupe.

House-style images — a logo that shows up in every issue — are dropped from
the `images[]` payload of `/v1/search` and `/v1/ask` at QUERY time, so the threshold
stays tunable without re-ingest. The bytes and the `media`/`media_refs` rows
must survive the filter untouched.

Only synthetic ids and a throwaway SQLite file are used.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.rag import media_filter
from polder_agent_jira.rag.media_filter import (
    filter_boilerplate_images,
    invalidate_ref_count_cache,
    media_ref_counts,
)
from polder_agent_jira.storage.database import Database

LOGO = "a" * 64  # referenced by many issues -> boilerplate
SCREENSHOT = "b" * 64  # referenced once -> real content
UNKNOWN = "c" * 64  # not in the database at all


@pytest.fixture(autouse=True)
def clean_cache() -> Iterator[None]:
    """The ref-count cache is process-global; never leak it between tests."""
    invalidate_ref_count_cache()
    yield
    invalidate_ref_count_cache()


def _seeded_db(tmp_path: Path, logo_refs: int = 25) -> Path:
    """Build a database where LOGO is referenced `logo_refs` times."""
    db_path = tmp_path / "data" / "jira.db"
    db = Database(db_path)
    db.initialize()
    db.upsert_media(LOGO, "png", "image/png", 9000, 200, 80)
    db.upsert_media(SCREENSHOT, "png", "image/png", 44000, 120, 120)
    for i in range(logo_refs):
        db.add_media_ref(LOGO, "issue", f"TEST-{i}", "logo.png", position=0)
    db.add_media_ref(SCREENSHOT, "issue", "TEST-1", "screen.png", position=1)
    db.close()
    return db_path


def _settings(db_path: Path, threshold: int = 20) -> Settings:
    return Settings(
        storage=StorageConfig(database_path=str(db_path)),
        media=MediaConfig(
            dir=str(db_path.parent / "media"),
            boilerplate_ref_threshold=threshold,
        ),
    )


def _hits() -> list[dict]:
    return [
        {
            "issue_key": "TEST-1",
            "chunk": "text",
            "score": 0.9,
            "images": [
                {"media_id": LOGO, "file_name": "logo.png", "mime": "image/png"},
                {"media_id": SCREENSHOT, "file_name": "screen.png", "mime": "image/png"},
            ],
        },
        {"issue_key": "TEST-2", "chunk": "no images", "score": 0.5, "images": []},
    ]


# --------------------------------------------------------------------------
# One query for a whole set of ids
# --------------------------------------------------------------------------


def test_bulk_count_matches_the_single_id_query(tmp_path: Path) -> None:
    db_path = _seeded_db(tmp_path)
    db = Database(db_path)
    db.initialize(read_only=True)
    try:
        bulk = db.count_media_refs_bulk([LOGO, SCREENSHOT, UNKNOWN])
        assert bulk == {LOGO: 25, SCREENSHOT: 1, UNKNOWN: 0}
        assert db.count_media_refs(LOGO) == 25
        assert db.count_media_refs(UNKNOWN) == 0
    finally:
        db.close()


def test_bulk_count_uses_a_single_statement(tmp_path: Path) -> None:
    """N ids must cost one round-trip, not N."""
    db_path = _seeded_db(tmp_path)
    db = Database(db_path)
    db.initialize(read_only=True)
    statements: list[str] = []
    try:
        db._get_conn().set_trace_callback(statements.append)
        db.count_media_refs_bulk([LOGO, SCREENSHOT, UNKNOWN])
        db._get_conn().set_trace_callback(None)
    finally:
        db.close()

    selects = [s for s in statements if "media_refs" in s]
    assert len(selects) == 1, f"expected one query, got {len(selects)}: {selects}"


def test_bulk_count_collapses_duplicates_and_handles_empty_input(tmp_path: Path) -> None:
    db_path = _seeded_db(tmp_path)
    db = Database(db_path)
    db.initialize(read_only=True)
    try:
        assert db.count_media_refs_bulk([LOGO, LOGO, "", LOGO]) == {LOGO: 25}
        assert db.count_media_refs_bulk([]) == {}
    finally:
        db.close()


# --------------------------------------------------------------------------
# The filter itself
# --------------------------------------------------------------------------


def test_images_above_the_threshold_are_dropped(tmp_path: Path) -> None:
    settings = _settings(_seeded_db(tmp_path), threshold=20)
    hits = _hits()

    dropped = filter_boilerplate_images(hits, settings)

    assert dropped == 1
    assert [i["media_id"] for i in hits[0]["images"]] == [SCREENSHOT]
    assert hits[1]["images"] == []


def test_threshold_zero_disables_the_filter(tmp_path: Path) -> None:
    settings = _settings(_seeded_db(tmp_path), threshold=0)
    hits = _hits()

    assert filter_boilerplate_images(hits, settings) == 0
    assert [i["media_id"] for i in hits[0]["images"]] == [LOGO, SCREENSHOT]


def test_threshold_is_inclusive_at_the_boundary(tmp_path: Path) -> None:
    """Exactly `threshold` references is still content; one more is not."""
    settings = _settings(_seeded_db(tmp_path, logo_refs=20), threshold=20)
    hits = _hits()
    assert filter_boilerplate_images(hits, settings) == 0

    invalidate_ref_count_cache()
    settings = _settings(_seeded_db(tmp_path, logo_refs=21), threshold=20)
    hits = _hits()
    assert filter_boilerplate_images(hits, settings) == 1


def test_raising_the_threshold_needs_no_reingest(tmp_path: Path) -> None:
    """Same database, different config value → different payload."""
    db_path = _seeded_db(tmp_path)

    hits = _hits()
    filter_boilerplate_images(hits, _settings(db_path, threshold=20))
    assert len(hits[0]["images"]) == 1

    hits = _hits()
    filter_boilerplate_images(hits, _settings(db_path, threshold=100))
    assert len(hits[0]["images"]) == 2

    # Nothing was removed from the database itself.
    db = Database(db_path)
    db.initialize(read_only=True)
    try:
        assert db.count_media_refs(LOGO) == 25
        assert db.get_media(LOGO) is not None
    finally:
        db.close()


def test_missing_database_degrades_to_keeping_every_image(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "data" / "absent.db", threshold=20)
    hits = _hits()

    assert filter_boilerplate_images(hits, settings) == 0
    assert len(hits[0]["images"]) == 2


def test_relative_database_path_resolves_against_the_project_root(tmp_path: Path) -> None:
    db_path = _seeded_db(tmp_path)
    settings = Settings(
        storage=StorageConfig(database_path="data/jira.db"),
        media=MediaConfig(dir=str(tmp_path / "media"), boilerplate_ref_threshold=20),
    )
    hits = _hits()

    assert filter_boilerplate_images(hits, settings, project_root=tmp_path) == 1
    assert db_path.exists()


# --------------------------------------------------------------------------
# mtime-based cache invalidation
# --------------------------------------------------------------------------


def test_counts_are_cached_per_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = _seeded_db(tmp_path)
    calls: list[list[str]] = []
    original = media_filter._query_counts

    def spy(path: Path, media_ids: list[str]) -> dict[str, int]:
        calls.append(list(media_ids))
        return original(path, media_ids)

    monkeypatch.setattr(media_filter, "_query_counts", spy)

    assert media_ref_counts(db_path, [LOGO, SCREENSHOT])[LOGO] == 25
    assert media_ref_counts(db_path, [LOGO, SCREENSHOT])[LOGO] == 25
    assert len(calls) == 1, "second lookup must be served from the cache"

    # A new id still costs exactly one extra query, only for that id.
    media_ref_counts(db_path, [LOGO, UNKNOWN])
    assert calls[1] == [UNKNOWN]


def test_cache_invalidates_on_the_database_mtime(tmp_path: Path) -> None:
    db_path = _seeded_db(tmp_path, logo_refs=5)
    assert media_ref_counts(db_path, [LOGO])[LOGO] == 5

    db = Database(db_path)
    db.initialize()
    for i in range(100, 130):
        db.add_media_ref(LOGO, "issue", f"TEST-{i}", "logo.png", position=0)
    db.close()
    # Force a distinct mtime: on a fast run the write can land in the same tick.
    stat = db_path.stat()
    os.utime(db_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    assert media_ref_counts(db_path, [LOGO])[LOGO] == 35


# --------------------------------------------------------------------------
# The /v1/search endpoint
# --------------------------------------------------------------------------


def test_search_endpoint_strips_boilerplate_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polder_agent_jira.rag.search as search_mod
    from polder_agent_jira.server.app import create_app

    db_path = _seeded_db(tmp_path)
    settings = Settings(
        storage=StorageConfig(database_path="data/jira.db"),
        media=MediaConfig(dir=str(tmp_path / "media"), boilerplate_ref_threshold=20),
    )
    monkeypatch.setattr(search_mod, "search", lambda *a, **k: _hits())

    client = TestClient(create_app(settings, project_root=tmp_path))
    body = client.post("/v1/search", json={"query": "anything"}).json()

    assert [i["media_id"] for i in body["hits"][0]["images"]] == [SCREENSHOT]
    assert body["hits"][1]["images"] == []
    assert db_path.exists()


def test_search_endpoint_keeps_everything_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polder_agent_jira.rag.search as search_mod
    from polder_agent_jira.server.app import create_app

    _seeded_db(tmp_path)
    settings = Settings(
        storage=StorageConfig(database_path="data/jira.db"),
        media=MediaConfig(dir=str(tmp_path / "media"), boilerplate_ref_threshold=0),
    )
    monkeypatch.setattr(search_mod, "search", lambda *a, **k: _hits())

    client = TestClient(create_app(settings, project_root=tmp_path))
    body = client.post("/v1/search", json={"query": "anything"}).json()

    assert [i["media_id"] for i in body["hits"][0]["images"]] == [LOGO, SCREENSHOT]


# --------------------------------------------------------------------------
# The /v1/ask synthesis path
# --------------------------------------------------------------------------


def test_synthesize_drops_boilerplate_before_building_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polder_agent_jira.rag import synthesize as synth_mod

    db_path = _seeded_db(tmp_path)
    settings = _settings(db_path, threshold=20)

    class _Stub:
        def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
            return "answer [1]"

    monkeypatch.setattr(synth_mod, "_select_backend", lambda *a, **k: _Stub())

    result = synth_mod.synthesize("question", _hits(), settings, tmp_path)

    assert [i["media_id"] for i in result["sources"][0]["images"]] == [SCREENSHOT]
    assert result["sources"][1]["images"] == []
