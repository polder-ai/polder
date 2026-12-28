"""Tests for GET /media/{media_id} (contract C3).

The PNG bytes are generated with Pillow inside the test; nothing is read from
exports/ or data/. The TestClient is used without its context
manager on purpose: entering it would run the startup hook, which loads the
bge-m3 embedding model.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_confluence.config import MediaConfig, Settings, StorageConfig
from polder_agent_confluence.server.app import MEDIA_CACHE_CONTROL, create_app
from polder_agent_confluence.storage.database import Database
from polder_sdk.mediastore import MediaStore


def _png_bytes(width: int = 120, height: int = 90) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _settings(tmp_path: Path) -> Settings:
    settings = Settings()
    settings.media = MediaConfig(dir="media")
    settings.storage = StorageConfig(database_path="confluence.db")
    return settings


@pytest.fixture
def client_and_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("polder_agent_confluence.server.app._preload_models", lambda settings: None)
    settings = _settings(tmp_path)
    app = create_app(settings, project_root=tmp_path)
    store = MediaStore(tmp_path / "media")
    return TestClient(app), store, tmp_path


def test_serves_stored_image_with_cache_headers(client_and_store) -> None:
    client, store, _ = client_and_store
    data = _png_bytes()
    record = store.put(data, ext="png")

    resp = client.get(f"/v1/media/{record.media_id}")

    assert resp.status_code == 200
    assert resp.content == data
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["etag"] == record.media_id
    assert resp.headers["cache-control"] == MEDIA_CACHE_CONTROL
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_mime_comes_from_the_media_table_when_available(client_and_store) -> None:
    client, store, root = client_and_store
    record = store.put(_png_bytes(), ext="png")

    db = Database(root / "confluence.db")
    db.initialize()
    db.upsert_media(record.media_id, "png", "image/webp", record.byte_size, 120, 90)
    db.close()

    resp = client.get(f"/v1/media/{record.media_id}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"


def test_unknown_media_id_returns_404(client_and_store) -> None:
    client, _, _ = client_and_store
    resp = client.get("/v1/media/" + "a" * 64)
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "bad_id",
    [
        "not-a-hash",
        "A" * 64,  # uppercase hex is rejected by ^[a-f0-9]{64}$
        "a" * 63,
        "a" * 65,
    ],
)
def test_invalid_media_id_is_rejected(client_and_store, bad_id: str) -> None:
    client, _, _ = client_and_store
    assert client.get(f"/v1/media/{bad_id}").status_code == 404


def test_path_traversal_attempt_is_rejected(client_and_store) -> None:
    client, _, _ = client_and_store
    resp = client.get("/v1/media/..%2F..%2Fconfig.yaml")
    assert resp.status_code == 404


# --- Thumbnail variants (?w=) -----------------------------------------------


def test_thumbnail_variant_is_smaller_and_has_its_own_etag(client_and_store) -> None:
    """The UI paints 96 px tiles; without ?w= it downloads the full original."""
    client, store, _ = client_and_store
    record = store.put(_noisy_png(1200, 900), ext="png")

    full = client.get(f"/v1/media/{record.media_id}")
    thumb = client.get(f"/v1/media/{record.media_id}?w=256")

    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/webp"
    assert len(thumb.content) < len(full.content) / 4
    # Different bytes must not share an ETag, or a cache answers a request for
    # the original with the 256 px render.
    assert thumb.headers["etag"] == f"{record.media_id}-w256"
    assert full.headers["etag"] == record.media_id
    assert thumb.headers["cache-control"] == MEDIA_CACHE_CONTROL
    assert thumb.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("query", ["w=999", "w=abc", "w=", "w=-256", "w=0"])
def test_an_unusable_width_serves_the_original(client_and_store, query: str) -> None:
    """A stray query parameter must never break an <img>."""
    client, store, _ = client_and_store
    data = _noisy_png(1200, 900)
    record = store.put(data, ext="png")

    resp = client.get(f"/v1/media/{record.media_id}?{query}")

    assert resp.status_code == 200
    assert resp.content == data
    assert resp.headers["etag"] == record.media_id


def test_svg_is_served_as_is(client_and_store) -> None:
    """Vector art needs no thumbnail — the browser scales it for free."""
    client, store, _ = client_and_store
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="600"/>'
    record = store.put(svg, ext="svg")

    resp = client.get(f"/v1/media/{record.media_id}?w=256")

    assert resp.content == svg
    assert resp.headers["etag"] == record.media_id


def test_a_small_original_is_not_upscaled(client_and_store) -> None:
    client, store, _ = client_and_store
    data = _noisy_png(120, 90)
    record = store.put(data, ext="png")

    resp = client.get(f"/v1/media/{record.media_id}?w=256")

    assert resp.content == data
    assert resp.headers["etag"] == record.media_id


def _noisy_png(width: int, height: int) -> bytes:
    """Incompressible PNG, so the thumbnail's size win is real rather than luck."""
    import os

    from PIL import Image

    img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
