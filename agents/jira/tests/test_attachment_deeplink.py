"""Tests for the per-image Jira attachment deep link (source_url).

Covers the whole chain: the attachment_id subselect in
`Database.get_media_for_issue`, the `_to_doc` / `issue_images` metadata
hand-off, the query-time `source_url` construction in synthesize.py, the
/search enrichment, and the config default. Everything runs on synthetic
in-memory fixtures; no export or runtime data is touched.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_jira.cli import rebuild_index
from polder_agent_jira.config import (
    DeeplinkConfig,
    MediaConfig,
    Settings,
    StorageConfig,
    load_config,
)
from polder_agent_jira.rag.index_manager import issue_images
from polder_agent_jira.rag.synthesize import (
    enrich_images_with_source_url,
    resolve_image_source_url,
)
from polder_agent_jira.server.app import create_app
from polder_agent_jira.storage.database import Database

ATTACHMENT_BASE = "https://issues.example.test/secure/attachment"
MEDIA_ID = "a" * 64


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _add_issue(db: Database, issue_key: str) -> None:
    """Minimal project + issue rows — the FK chain
    attachments → issues → projects is enforced (PRAGMA foreign_keys=ON)."""
    project_key = issue_key.split("-")[0]
    db.upsert_project(project_key, name=project_key)
    db.upsert_issue(
        project_key=project_key,
        issue_key=issue_key,
        summary="Title",
        full_text="body",
        extraction_version=1,
    )


def _add_image(
    db: Database, issue_key: str, file_name: str, media_id: str = MEDIA_ID, position: int = 0
) -> None:
    _add_issue(db, issue_key)
    db.upsert_media(media_id, "png", "image/png", 12345, 800, 600)
    db.add_media_ref(media_id, "issue", issue_key, file_name, position=position)


# ---------------------------------------------------------------------------
# Database join: attachment_id via (issue_key, file_name) subselect
# ---------------------------------------------------------------------------


def test_get_media_for_issue_resolves_attachment_id(db: Database) -> None:
    _add_image(db, "TEST-1", "screenshot.png")
    db.upsert_attachment("TEST-1", "78512564", file_name="screenshot.png", mime="image/png")

    rows = db.get_media_for_issue("TEST-1")
    assert len(rows) == 1
    assert rows[0]["attachment_id"] == "78512564"


def test_get_media_for_issue_matches_file_name_case_insensitively(
    db: Database,
) -> None:
    _add_image(db, "TEST-1", "Screen_Shot.PNG")
    db.upsert_attachment("TEST-1", "30001", file_name="screen_shot.png", mime="image/png")

    rows = db.get_media_for_issue("TEST-1")
    assert rows[0]["attachment_id"] == "30001"


def test_get_media_for_issue_picks_duplicate_deterministically(
    db: Database,
) -> None:
    """Same file name attached twice → the earliest attachments row wins."""
    _add_image(db, "TEST-1", "screenshot.png")
    db.upsert_attachment("TEST-1", "30002", file_name="screenshot.png", mime="image/png")
    db.upsert_attachment("TEST-1", "30009", file_name="SCREENSHOT.png", mime="image/png")

    rows = db.get_media_for_issue("TEST-1")
    assert rows[0]["attachment_id"] == "30002"


def test_get_media_for_issue_without_attachment_row_yields_null(
    db: Database,
) -> None:
    _add_image(db, "TEST-1", "pasted.png")

    rows = db.get_media_for_issue("TEST-1")
    assert len(rows) == 1
    assert rows[0]["attachment_id"] is None


def test_get_media_for_issue_scopes_attachments_to_the_issue(
    db: Database,
) -> None:
    """An attachment with the same file name on ANOTHER issue must not match."""
    _add_image(db, "TEST-1", "screenshot.png")
    _add_issue(db, "TEST-2")
    db.upsert_attachment("TEST-2", "40001", file_name="screenshot.png", mime="image/png")

    rows = db.get_media_for_issue("TEST-1")
    assert rows[0]["attachment_id"] is None


# ---------------------------------------------------------------------------
# Rebuild path: _to_doc → issue_images → images[] payload
# ---------------------------------------------------------------------------


def test_to_doc_carries_attachment_id_into_images_lookup(db: Database) -> None:
    _add_image(db, "TEST-1", "screen.png")
    db.upsert_attachment("TEST-1", "78512564", file_name="screen.png", mime="image/png")
    issue = {
        "issue_key": "TEST-1",
        "project_key": "TEST",
        "summary": "Title",
        "full_text": "body",
        "status": "Open",
        "updated": "2026-01-02",
    }

    doc = rebuild_index._to_doc(issue, db)
    assert doc["_images_by_name"]["screen.png"]["attachment_id"] == "78512564"


def test_to_doc_defaults_missing_attachment_id_to_empty_string(
    db: Database,
) -> None:
    _add_image(db, "TEST-1", "pasted.png")
    issue = {
        "issue_key": "TEST-1",
        "project_key": "TEST",
        "summary": "Title",
        "full_text": "body",
    }

    doc = rebuild_index._to_doc(issue, db)
    assert doc["_images_by_name"]["pasted.png"]["attachment_id"] == ""


def test_issue_images_payload_includes_attachment_id() -> None:
    by_name = {
        "with_id.png": {"media_id": "1" * 64, "mime": "image/png", "attachment_id": "78512564"},
        "without_id.png": {"media_id": "2" * 64, "mime": "image/png"},
    }

    images = {i["file_name"]: i for i in issue_images(by_name, cap=4)}
    assert images["with_id.png"]["attachment_id"] == "78512564"
    # Lookups from before deep links existed (no attachment_id) flatten to "",
    # never a KeyError.
    assert images["without_id.png"]["attachment_id"] == ""


# ---------------------------------------------------------------------------
# Query time: source_url construction
# ---------------------------------------------------------------------------


def test_resolve_image_source_url_builds_the_secure_attachment_form() -> None:
    image = {"attachment_id": "78512564", "file_name": "screenshot.png"}
    assert resolve_image_source_url(image, ATTACHMENT_BASE) == (
        "https://issues.example.test/secure/attachment/78512564/screenshot.png"
    )


def test_resolve_image_source_url_percent_encodes_the_file_name() -> None:
    image = {"attachment_id": "1", "file_name": "scréen shot #2&more.png"}
    url = resolve_image_source_url(image, ATTACHMENT_BASE + "/")
    assert url == (f"{ATTACHMENT_BASE}/1/scr%C3%A9en%20shot%20%232%26more.png")


@pytest.mark.parametrize(
    "image",
    [
        {"file_name": "old-shard.png"},  # no attachment_id at all
        {"attachment_id": "", "file_name": "x.png"},  # flattened to ""
        {"attachment_id": "  ", "file_name": "x.png"},
        {"attachment_id": "123", "file_name": ""},  # no file name
        {"attachment_id": "123"},
    ],
)
def test_resolve_image_source_url_returns_empty_when_unresolvable(
    image: dict,
) -> None:
    assert resolve_image_source_url(image, ATTACHMENT_BASE) == ""


def test_resolve_image_source_url_requires_a_base() -> None:
    image = {"attachment_id": "123", "file_name": "x.png"}
    assert resolve_image_source_url(image, "") == ""


def test_enrich_images_adds_source_url_and_omits_it_for_old_entries() -> None:
    images = [
        {"media_id": "1" * 64, "file_name": "new.png", "attachment_id": "42"},
        # Old-shard entry: no attachment_id → no source_url key, ever.
        {"media_id": "2" * 64, "file_name": "old.png"},
    ]

    enriched = enrich_images_with_source_url(images, ATTACHMENT_BASE)
    assert enriched[0]["source_url"] == f"{ATTACHMENT_BASE}/42/new.png"
    assert "source_url" not in enriched[1]
    # The originals are shared with the in-memory shard metadata records and
    # must never be mutated.
    assert "source_url" not in images[0]


def test_synthesize_sources_carry_image_source_urls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from polder_agent_jira.rag import synthesize as synthesize_mod

    class _StubBackend:
        def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
            return "answer [1]"

    monkeypatch.setattr(synthesize_mod, "_select_backend", lambda cfg, root: _StubBackend())

    settings = Settings(storage=StorageConfig(database_path=":memory:"))
    hits = [
        {
            "issue_key": "TEST-1",
            "project_key": "TEST",
            "chunk": "text",
            "score": 0.9,
            "images": [
                {"media_id": "1" * 64, "file_name": "new.png", "attachment_id": "78512564"},
                {"media_id": "2" * 64, "file_name": "old.png"},
            ],
        }
    ]

    result = synthesize_mod.synthesize("question?", hits, settings, tmp_path)
    images = result["sources"][0]["images"]
    assert images[0]["source_url"] == f"{ATTACHMENT_BASE}/78512564/new.png"
    assert "source_url" not in images[1]


# ---------------------------------------------------------------------------
# /search endpoint enrichment
# ---------------------------------------------------------------------------


def test_search_hits_get_source_url_and_old_entries_stay_bare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polder_agent_jira.rag.search as search_mod

    settings = Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(tmp_path / "media")),
    )
    hits = [
        {
            "issue_key": "TEST-1",
            "chunk": "text with an image",
            "score": 0.9,
            "images": [
                {
                    "media_id": "1" * 64,
                    "file_name": "screen shot.png",
                    "mime": "image/png",
                    "attachment_id": "78512564",
                },
                # Old-shard entry without attachment_id keeps working.
                {"media_id": "2" * 64, "file_name": "old.png", "mime": "image/png"},
            ],
        },
        {"issue_key": "TEST-2", "chunk": "text", "score": 0.8},
    ]
    monkeypatch.setattr(search_mod, "search", lambda *args, **kwargs: hits)

    client = TestClient(create_app(settings, project_root=tmp_path))
    body = client.post("/v1/search", json={"query": "anything"}).json()

    images = body["hits"][0]["images"]
    assert images[0]["source_url"] == (f"{ATTACHMENT_BASE}/78512564/screen%20shot.png")
    assert images[1]["source_url"] is None
    assert body["hits"][1]["images"] == []


# ---------------------------------------------------------------------------
# Config default
# ---------------------------------------------------------------------------


def test_deeplink_config_attachment_base_url_default() -> None:
    assert DeeplinkConfig().attachment_base_url == ATTACHMENT_BASE


def test_load_config_defaults_attachment_base_url_when_absent(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        'deeplink:\n  base_url: "https://other.example.test/browse"\n',
        encoding="utf-8",
    )

    settings = load_config(config)
    assert settings.deeplink.base_url == "https://other.example.test/browse"
    assert settings.deeplink.attachment_base_url == ATTACHMENT_BASE


def test_load_config_reads_attachment_base_url_when_present(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "deeplink:\n"
        '  base_url: "https://other.example.test/browse"\n'
        '  attachment_base_url: "https://other.example.test/secure/attachment"\n',
        encoding="utf-8",
    )

    settings = load_config(config)
    assert settings.deeplink.attachment_base_url == ("https://other.example.test/secure/attachment")
