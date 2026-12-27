"""Tests for the media endpoint and the issue-level image mapping on chunks.

Only synthetic bytes are used; no export or runtime data is touched.
"""

from __future__ import annotations

import io
import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_jira.cli import rebuild_index
from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.server.app import create_app
from polder_sdk.mediastore import MediaStore

UNKNOWN_ID = "a" * 64


def _png(width: int = 80, height: int = 64) -> bytes:
    from PIL import Image

    raw = random.Random(3).randbytes(width * height * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def client_and_media(tmp_path: Path) -> tuple[TestClient, str, bytes]:
    media_root = tmp_path / "media"
    settings = Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(media_root)),
    )
    data = _png()
    record = MediaStore(media_root).put(data, ext="png", mime="image/png")
    app = create_app(settings, project_root=tmp_path)
    return TestClient(app), record.media_id, data


def test_media_endpoint_serves_bytes_with_cache_headers(client_and_media) -> None:
    client, media_id, data = client_and_media
    res = client.get(f"/v1/media/{media_id}")

    assert res.status_code == 200
    assert res.content == data
    assert res.headers["content-type"] == "image/png"
    assert res.headers["etag"] == media_id
    assert res.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert res.headers["x-content-type-options"] == "nosniff"


def test_media_endpoint_404s_on_unknown_id(client_and_media) -> None:
    client, _, _ = client_and_media
    assert client.get(f"/v1/media/{UNKNOWN_ID}").status_code == 404


@pytest.mark.parametrize(
    "bad_id",
    [
        "not-a-hash",
        "A" * 64,  # uppercase hex is not accepted
        "b" * 63,  # too short
        "b" * 65,  # too long
        "..%2f..%2fconfig.yaml",
    ],
)
def test_media_endpoint_rejects_malformed_ids(client_and_media, bad_id: str) -> None:
    client, _, _ = client_and_media
    assert client.get(f"/v1/media/{bad_id}").status_code == 404


def test_search_hits_always_carry_an_images_field(
    client_and_media,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, media_id, _ = client_and_media
    import polder_agent_jira.rag.search as search_mod

    hits = [
        {"issue_key": "TEST-1", "chunk": "text", "score": 0.9},
        {
            "issue_key": "TEST-2",
            "chunk": "text with an image",
            "score": 0.8,
            "images": [{"media_id": media_id, "file_name": "x.png", "mime": "image/png"}],
        },
    ]
    monkeypatch.setattr(search_mod, "search", lambda *args, **kwargs: hits)

    body = client.post("/v1/search", json={"query": "anything"}).json()

    assert body["hits"][0]["images"] == []
    assert body["hits"][1]["images"][0]["media_id"] == media_id


def test_issue_images_dedupes_and_caps() -> None:
    from polder_agent_jira.rag.index_manager import issue_images

    by_name = {
        f"img{i}.png": {
            "media_id": f"{i}" * 64,
            "mime": "image/png",
            "caption": "",
            "width": 100,
            "height": 80,
        }
        for i in range(6)
    }
    # Same bytes attached twice under different names → one entry.
    by_name["duplicate.png"] = {**by_name["img0.png"]}

    images = issue_images(by_name, cap=4)
    assert len(images) == 4
    assert len({i["media_id"] for i in images}) == 4
    assert images[0]["file_name"] == "img0.png"
    assert images[0]["mime"] == "image/png"

    assert issue_images(None, cap=4) == []
    assert issue_images(by_name, cap=0) == []


def test_to_doc_attaches_issue_images_from_db(tmp_path: Path) -> None:
    """rebuild_index._to_doc hands images to IndexManager under an internal
    underscore key that must never be persisted."""
    from polder_agent_jira.storage.database import Database

    db = Database(":memory:")
    db.initialize()
    media_id = "c" * 64
    db.upsert_media(media_id, "png", "image/png", 12345, 800, 600, ocr_text="text")
    db.add_media_ref(media_id, "issue", "TEST-1", "screen.png", position=0)

    issue = {
        "issue_key": "TEST-1",
        "project_key": "TEST",
        "summary": "Title",
        "full_text": "body",
        "status": "Open",
        "updated": "2026-01-02",
    }
    doc = rebuild_index._to_doc(issue, db)
    db.close()

    assert doc["_images_by_name"]["screen.png"]["media_id"] == media_id
    assert doc["_images_by_name"]["screen.png"]["width"] == 800
    assert not any(k.startswith("_") for k in doc["metadata"])

    # Without a db handle the document keeps its pre-media shape.
    assert "_images_by_name" not in rebuild_index._to_doc(issue)


# --- Thumbnail variants (?w=) -----------------------------------------------


@pytest.fixture
def client_and_large_media(tmp_path: Path) -> tuple[TestClient, str, bytes]:
    """A source big enough that a 256 px thumbnail is a real saving."""
    media_root = tmp_path / "media"
    settings = Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(media_root)),
    )
    data = _png(1200, 900)
    record = MediaStore(media_root).put(data, ext="png", mime="image/png")
    return TestClient(create_app(settings, project_root=tmp_path)), record.media_id, data


def test_thumbnail_variant_is_smaller_and_has_its_own_etag(
    client_and_large_media,
) -> None:
    client, media_id, data = client_and_large_media

    resp = client.get(f"/v1/media/{media_id}?w=256")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"
    assert len(resp.content) < len(data) / 4
    # Different bytes must not share an ETag with the original.
    assert resp.headers["etag"] == f"{media_id}-w256"
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("query", ["w=999", "w=abc", "w="])
def test_an_unusable_width_serves_the_original(
    client_and_large_media,
    query: str,
) -> None:
    """A stray query parameter must never break an <img>."""
    client, media_id, data = client_and_large_media

    resp = client.get(f"/v1/media/{media_id}?{query}")

    assert resp.status_code == 200
    assert resp.content == data
    assert resp.headers["etag"] == media_id
