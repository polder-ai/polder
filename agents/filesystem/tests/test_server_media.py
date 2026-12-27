"""Server tests: GET /media/{media_id}, the boilerplate image filter, and the status page.

The store is built in-test from generated PNG bytes; nothing here reads the
real data/ directory. The media endpoint is the only way an image ever leaves
the agent, so the id validation and the 404-on-anything-unknown behavior are
the interesting part.
"""

import io
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.config import EmbeddingsConfig, MediaConfig, Settings
from polder_agent_filesystem.rag.search import SearchOutcome
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database
from polder_sdk.mediastore import MediaStore


def _png_bytes(width: int = 128, height: int = 128) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path):
    """App + db + a single stored image, all inside tmp_path."""
    settings = Settings()
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))

    db = Database(":memory:")
    db.initialize()

    blob = _png_bytes()
    record = MediaStore(Path(settings.media.dir)).put(blob, ext="png", mime="image/png")
    db.upsert_media_for_file(
        "/srv/share/general/manual.docx",
        [
            {
                "media_id": record.media_id,
                "ext": "png",
                "mime": "image/png",
                "byte_size": record.byte_size,
                "width": 128,
                "height": 128,
                "ocr_text": "Save button",
                "file_name": "image1.png",
                "position": 0,
            }
        ],
    )

    with TestClient(create_app(settings, db)) as client:
        yield client, record.media_id, blob, db
    db.close()


def test_media_returns_the_bytes_with_the_stored_content_type(env):
    client, media_id, blob, _ = env
    res = client.get(f"/v1/media/{media_id}")
    assert res.status_code == 200
    assert res.content == blob
    assert res.headers["content-type"] == "image/png"


def test_media_is_immutably_cacheable_and_etagged_by_id(env):
    client, media_id, _, _ = env
    res = client.get(f"/v1/media/{media_id}")
    assert res.headers["etag"] == media_id
    assert res.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert res.headers["x-content-type-options"] == "nosniff"


def test_unknown_media_id_is_404(env):
    client, _, _, _ = env
    assert client.get(f"/v1/media/{'b' * 64}").status_code == 404


@pytest.mark.parametrize(
    "bad_id",
    [
        "simply-not-a-hash",
        "a" * 63,  # one hex char short
        "A" * 64,  # uppercase is not our alphabet
        "a" * 63 + "g",  # not hex
        "..%2F..%2Fconfig.yaml",
    ],
)
def test_malformed_media_id_is_404_not_a_lookup(env, bad_id):
    """The regex is what keeps the store lookup from taking a path."""
    client, _, _, _ = env
    assert client.get(f"/v1/media/{bad_id}").status_code == 404


def test_bytes_without_a_db_row_still_serve_with_a_sniffed_type(env, tmp_path):
    """A media row can lag behind the store (crash between write and commit);
    the extension still yields a usable content type."""
    client, _, _, _ = env
    orphan = MediaStore(tmp_path / "media").put(_png_bytes(64, 64), ext="png")
    res = client.get(f"/v1/media/{orphan.media_id}")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"


def test_search_hits_and_sources_always_carry_an_images_field():
    """Clients never have to branch on a missing field."""
    from polder_agent_filesystem.rag.synthesize import build_sources_payload

    payload = build_sources_payload(
        [
            {"title": "a.docx", "chunk": "text"},
            {
                "title": "b.docx",
                "chunk": "text",
                "images": [{"media_id": "a" * 64, "file_name": "image1.png"}],
            },
        ]
    )
    assert payload[0]["images"] == []
    assert payload[1]["images"][0]["media_id"] == "a" * 64


# --- Query-time corpus dedupe ---------------------------------------------------
# A media_id claimed by dozens of documents is house style, not content. The
# filter runs on the way OUT so the threshold stays tunable without re-ingest.

LOGO_ID = "a" * 64  # on every letterhead
SCREENSHOT_ID = "b" * 64  # in one manual


@pytest.fixture(autouse=True)
def _clean_ref_count_cache():
    from polder_agent_filesystem.rag.media_filter import invalidate_ref_count_cache

    invalidate_ref_count_cache()
    yield
    invalidate_ref_count_cache()


def _hit(*media_ids: str) -> dict:
    return {
        "title": "manual.docx",
        "chunk": "text",
        "score": 0.9,
        "images": [{"media_id": m, "file_name": f"{m[:4]}.png"} for m in media_ids],
    }


def _seed_refs(db, logo_sources: int = 25, screenshot_sources: int = 1) -> None:
    for i in range(logo_sources):
        db.upsert_media_for_file(
            f"/srv/share/letters/letter{i}.docx",
            [
                {
                    "media_id": LOGO_ID,
                    "ext": "png",
                    "mime": "image/png",
                    "byte_size": 6000,
                    "width": 128,
                    "height": 128,
                    "ocr_text": "",
                    "file_name": "logo.png",
                    "position": 0,
                }
            ],
        )
    for i in range(screenshot_sources):
        db.upsert_media_for_file(
            f"/srv/share/manuals/manual{i}.docx",
            [
                {
                    "media_id": SCREENSHOT_ID,
                    "ext": "png",
                    "mime": "image/png",
                    "byte_size": 60000,
                    "width": 640,
                    "height": 480,
                    "ocr_text": "Save button",
                    "file_name": "image1.png",
                    "position": 0,
                }
            ],
        )


def test_filter_drops_only_the_over_referenced_image(env):
    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    _, _, _, db = env
    _seed_refs(db)
    hits = [_hit(LOGO_ID, SCREENSHOT_ID)]

    dropped = filter_boilerplate_images(hits, db, threshold=20)

    assert dropped == 1
    assert [i["media_id"] for i in hits[0]["images"]] == [SCREENSHOT_ID]


def test_threshold_zero_disables_the_filter(env):
    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    _, _, _, db = env
    _seed_refs(db, logo_sources=100)
    hits = [_hit(LOGO_ID, SCREENSHOT_ID)]

    assert filter_boilerplate_images(hits, db, threshold=0) == 0
    assert len(hits[0]["images"]) == 2


def test_an_image_exactly_on_the_threshold_is_kept(env):
    """'exceeds' is >, not >=: 20 refs at a threshold of 20 stays."""
    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    _, _, _, db = env
    _seed_refs(db, logo_sources=20)
    hits = [_hit(LOGO_ID)]

    assert filter_boilerplate_images(hits, db, threshold=20) == 0
    assert len(hits[0]["images"]) == 1


def test_the_filter_never_touches_the_store_or_the_rows(env):
    """Filtered images stay available: only the payload is trimmed."""
    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    _client, _, _, db = env
    _seed_refs(db)
    filter_boilerplate_images([_hit(LOGO_ID)], db, threshold=20)

    assert db.get_media(LOGO_ID) is not None
    assert len(db.get_media_for_file("/srv/share/letters/letter0.docx")) == 1


def test_search_endpoint_drops_boilerplate_images(env, monkeypatch):
    client, _media_id, _, db = env
    _seed_refs(db)
    monkeypatch.setattr(
        "polder_agent_filesystem.rag.search.search_detailed",
        lambda *a, **kw: SearchOutcome([_hit(LOGO_ID, SCREENSHOT_ID)]),
    )

    res = client.post("/v1/search", json={"query": "how do I add a signature"})

    assert res.status_code == 200
    images = res.json()["hits"][0]["images"]
    assert [i["media_id"] for i in images] == [SCREENSHOT_ID]


class _StubInference:
    """Stands in for the shared inference server; no socket is opened."""

    def __init__(self, *_a, **_kw):
        pass

    def chat_completion(self, **_kw) -> str:
        return "The screen shows the Save button [1]."

    def close(self) -> None:
        pass


def test_ask_drops_boilerplate_before_the_sources_payload(env, monkeypatch):
    """/v1/ask goes through synthesize(), which must filter before the payload."""
    client, _, _, db = env
    _seed_refs(db)
    monkeypatch.setattr(
        "polder_agent_filesystem.rag.search.search_detailed",
        lambda *a, **kw: SearchOutcome([_hit(LOGO_ID, SCREENSHOT_ID)]),
    )
    monkeypatch.setattr("polder_agent_filesystem.rag.synthesize.InferenceClient", _StubInference)

    res = client.post("/v1/ask", json={"question": "what does the screen look like"})

    assert res.status_code == 200
    sources = res.json()["sources"]
    assert [i["media_id"] for i in sources[0]["images"]] == [SCREENSHOT_ID]


def test_ask_also_filters_when_synthesis_is_disabled(env, monkeypatch):
    """synthesize() has two exits; the 'disabled' one must filter as well."""
    from polder_agent_filesystem.config import ResearchConfig, Settings
    from polder_agent_filesystem.rag.synthesize import synthesize

    _, _, _, db = env
    _seed_refs(db)
    settings = Settings()
    settings.research = ResearchConfig(enabled=False)
    hits = [_hit(LOGO_ID, SCREENSHOT_ID)]

    result = synthesize("what does the screen look like", hits, settings, db)

    # settings.language defaults to English: the "disabled" message of the catalog.
    assert "disabled" in result["answer"]
    assert [i["media_id"] for i in result["sources"][0]["images"]] == [SCREENSHOT_ID]


def test_ref_counts_are_cached_until_the_database_file_changes(tmp_path):
    """Same pattern as the shard cache in search.py: memoize per process,
    invalidate on the mtime of the database file."""
    import os

    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    path = tmp_path / "filesystem.db"
    db = Database(path)
    db.initialize()
    _seed_refs(db, logo_sources=25)

    queries: list[str] = []
    original = db.count_media_refs
    db.count_media_refs = lambda ids: (queries.append(ids), original(ids))[1]

    assert filter_boilerplate_images([_hit(LOGO_ID)], db, 20) == 1
    assert filter_boilerplate_images([_hit(LOGO_ID)], db, 20) == 1
    assert len(queries) == 1, "the second answer must not re-query"

    # A pipeline run touches the file -> the next answer re-reads the counts.
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 10))
    assert filter_boilerplate_images([_hit(LOGO_ID)], db, 20) == 1
    assert len(queries) == 2
    db.close()


def test_an_unknown_media_id_is_never_filtered(env):
    """A shard can outlive its rows; an image with no ref count is content
    until proven otherwise."""
    from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images

    _, _, _, db = env
    hits = [_hit("c" * 64)]
    assert filter_boilerplate_images(hits, db, threshold=1) == 0
    assert len(hits[0]["images"]) == 1


# --- Thumbnail variants (?w=) -----------------------------------------------


@pytest.fixture
def big_env(tmp_path):
    """Same app, but with a source big enough for a 256 px thumbnail to pay off."""
    settings = Settings()
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))

    db = Database(":memory:")
    db.initialize()
    blob = _png_bytes(1200, 900)
    record = MediaStore(Path(settings.media.dir)).put(blob, ext="png", mime="image/png")
    with TestClient(create_app(settings, db)) as client:
        yield client, record.media_id, blob
    db.close()


def test_thumbnail_variant_is_smaller_and_has_its_own_etag(big_env):
    """The UI paints 96 px tiles; without ?w= it downloads the full original."""
    client, media_id, blob = big_env

    res = client.get(f"/v1/media/{media_id}?w=256")

    assert res.status_code == 200
    assert res.headers["content-type"] == "image/webp"
    assert len(res.content) < len(blob) / 4
    # Different bytes must not share an ETag with the original, or a cache
    # answers a request for the full image with the 256 px render.
    assert res.headers["etag"] == f"{media_id}-w256"
    assert res.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("query", ["w=999", "w=abc", "w="])
def test_an_unusable_width_serves_the_original(big_env, query):
    """A stray query parameter must never break an <img>."""
    client, media_id, blob = big_env

    res = client.get(f"/v1/media/{media_id}?{query}")

    assert res.status_code == 200
    assert res.content == blob
    assert res.headers["etag"] == media_id


# --- Status page --------------------------------------------------------------


def test_the_status_page_escapes_everything_it_interpolates(tmp_path, monkeypatch):
    """Domain keys come from LLM output in the database, shard names from file
    names, the title from configuration: none of them may inject markup."""
    payload = "<script>alert(1)</script>"
    settings = Settings()
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))
    settings.pipeline.name = f'Files {payload}"'
    db = Database(":memory:")
    db.initialize()
    monkeypatch.setattr(
        db,
        "get_stats",
        lambda: {
            "total": 1,
            "missing": 0,
            "errors": 0,
            "by_domain": [{"domain": payload, "files": 1}],
        },
    )
    monkeypatch.setattr(
        "polder_agent_filesystem.rag.search.discover_shards", lambda _cfg: [payload]
    )

    with TestClient(create_app(settings, db)) as client:
        res = client.get("/")
    db.close()

    assert res.status_code == 200
    assert "<script>" not in res.text
    assert res.text.count("&lt;script&gt;alert(1)&lt;/script&gt;") == 4  # title, h1, shards, row
    assert '<html lang="en">' in res.text


def test_the_status_page_follows_the_configured_language(tmp_path):
    from polder_agent_filesystem.config import message_catalog

    settings = Settings()
    settings.language = "nl"
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))
    db = Database(":memory:")
    db.initialize()
    with TestClient(create_app(settings, db)) as client:
        res = client.get("/")
    db.close()

    catalog = message_catalog("nl")
    assert f'<html lang="{catalog.get("server.status_page.html_lang")}">' in res.text
    assert f"<th>{catalog.get('server.status_page.column_files')}</th>" in res.text
