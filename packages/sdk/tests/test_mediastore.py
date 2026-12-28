"""Unit tests for the shared MediaStore, focused on the OCR sidecar cache.

Everything here works on synthetic bytes in pytest's tmp_path — no real
data, no exports, no Tesseract. Pillow is optional for the store itself:
``put()`` degrades to ``width=height=None`` without it. The thumbnail tests
generate their images with Pillow, which the workspace dev dependencies
provide.
"""

from __future__ import annotations

import hashlib

import pytest

from polder_sdk.mediastore import OCR_SIDECAR_SUFFIX, MediaStore

PARAMS = "tesseract|eng+fra|--psm 3"
OTHER_PARAMS = "tesseract|eng|--psm 6"

MEDIA_ID = hashlib.sha256(b"synthetic-image-bytes").hexdigest()


def _store(tmp_path) -> MediaStore:
    return MediaStore(tmp_path / "media")


def test_get_ocr_without_params_takes_text_read_with_any_settings(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.get_ocr(MEDIA_ID, params=None) is None
    store.put_ocr(MEDIA_ID, "Emergency stop", params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=None) == "Emergency stop"
    assert store.get_ocr(MEDIA_ID, params="other settings") is None


def test_get_ocr_returns_none_when_nothing_cached(tmp_path) -> None:
    assert _store(tmp_path).get_ocr(MEDIA_ID, params=PARAMS) is None


def test_put_then_get_round_trips_text(tmp_path) -> None:
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "Emergency stop left of the line", params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=PARAMS) == "Emergency stop left of the line"


def test_empty_text_is_cached_and_distinct_from_a_miss(tmp_path) -> None:
    """An image without readable text must not be re-OCR'd every run."""
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "", params=PARAMS)
    cached = store.get_ocr(MEDIA_ID, params=PARAMS)
    assert cached == ""
    assert cached is not None


def test_multiline_text_survives_the_round_trip(tmp_path) -> None:
    store = _store(tmp_path)
    text = "line 1\nline 2\n\nline 4 after an empty line\n"
    store.put_ocr(MEDIA_ID, text, params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=PARAMS) == text


def test_unicode_text_survives_the_round_trip(tmp_path) -> None:
    store = _store(tmp_path)
    text = "Controls — press «OK», temperature 20 °C, naïve façade, ⚠ caution"
    store.put_ocr(MEDIA_ID, text, params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=PARAMS) == text


def test_sidecar_is_written_as_utf8_next_to_the_bytes(tmp_path) -> None:
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "héllo", params=PARAMS)
    sidecar = tmp_path / "media" / MEDIA_ID[:2] / f"{MEDIA_ID}{OCR_SIDECAR_SUFFIX}"
    assert sidecar.exists()
    raw = sidecar.read_bytes()
    assert raw == f"{PARAMS}\nhéllo".encode()
    # First line is the fingerprint, the rest is the text.
    assert raw.split(b"\n", 1)[0].decode() == PARAMS


def test_different_params_invalidate_the_cache(tmp_path) -> None:
    """A change of OCR language or page-segmentation mode must not keep
    serving stale text."""
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "old text", params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=OTHER_PARAMS) is None
    # The old fingerprint still resolves, so the check is on params, not on
    # the file having been dropped.
    assert store.get_ocr(MEDIA_ID, params=PARAMS) == "old text"


def test_rewriting_with_new_params_replaces_the_entry(tmp_path) -> None:
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "old text", params=PARAMS)
    store.put_ocr(MEDIA_ID, "new text", params=OTHER_PARAMS)
    assert store.get_ocr(MEDIA_ID, params=OTHER_PARAMS) == "new text"
    assert store.get_ocr(MEDIA_ID, params=PARAMS) is None


def test_empty_params_is_a_valid_fingerprint(tmp_path) -> None:
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "text")
    assert store.get_ocr(MEDIA_ID) == "text"
    assert store.get_ocr(MEDIA_ID, params=PARAMS) is None


def test_params_with_newlines_do_not_corrupt_the_format(tmp_path) -> None:
    store = _store(tmp_path)
    messy = "tesseract\neng+fra\n--psm 3"
    store.put_ocr(MEDIA_ID, "text", params=messy)
    assert store.get_ocr(MEDIA_ID, params=messy) == "text"
    assert store.get_ocr(MEDIA_ID, params="tesseract eng+fra --psm 3") == "text"
    assert store.get_ocr(MEDIA_ID, params=PARAMS) is None


def test_unreadable_sidecar_counts_as_absent(tmp_path) -> None:
    """Corrupt bytes must yield a cache miss, never an exception."""
    store = _store(tmp_path)
    sidecar = tmp_path / "media" / MEDIA_ID[:2] / f"{MEDIA_ID}{OCR_SIDECAR_SUFFIX}"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_bytes(b"\xff\xfe\x00invalid utf-8\n text")
    assert store.get_ocr(MEDIA_ID, params=PARAMS) is None


def test_sidecar_without_a_fingerprint_line_counts_as_absent(tmp_path) -> None:
    store = _store(tmp_path)
    sidecar = tmp_path / "media" / MEDIA_ID[:2] / f"{MEDIA_ID}{OCR_SIDECAR_SUFFIX}"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_bytes(b"truncated, no newline at all")
    assert store.get_ocr(MEDIA_ID, params="") is None


def test_directory_in_place_of_the_sidecar_counts_as_absent(tmp_path) -> None:
    store = _store(tmp_path)
    sidecar = tmp_path / "media" / MEDIA_ID[:2] / f"{MEDIA_ID}{OCR_SIDECAR_SUFFIX}"
    sidecar.mkdir(parents=True)
    assert store.get_ocr(MEDIA_ID, params=PARAMS) is None


def test_put_ocr_leaves_no_temp_files_behind(tmp_path) -> None:
    store = _store(tmp_path)
    store.put_ocr(MEDIA_ID, "text", params=PARAMS)
    leftovers = [p for p in (tmp_path / "media").rglob("*.part")]
    assert leftovers == []


def test_cache_is_keyed_per_media_id(tmp_path) -> None:
    store = _store(tmp_path)
    other_id = hashlib.sha256(b"another-image").hexdigest()
    store.put_ocr(MEDIA_ID, "first", params=PARAMS)
    store.put_ocr(other_id, "second", params=PARAMS)
    assert store.get_ocr(MEDIA_ID, params=PARAMS) == "first"
    assert store.get_ocr(other_id, params=PARAMS) == "second"


def test_ocr_cache_sits_next_to_the_stored_bytes(tmp_path) -> None:
    """The sidecar shares the shard directory with the image it describes."""
    store = _store(tmp_path)
    data = b"\x89PNG\r\n\x1a\n synthetic, not a decodable image"
    record = store.put(data, ext="png")
    store.put_ocr(record.media_id, "screenshot", params=PARAMS)
    found = store.find(record.media_id)
    assert found is not None
    sidecar = found.with_name(f"{record.media_id}{OCR_SIDECAR_SUFFIX}")
    assert sidecar.exists()
    assert sidecar.parent == found.parent
    assert store.get_ocr(record.media_id, params=PARAMS) == "screenshot"


def test_put_still_stores_bytes_idempotently(tmp_path) -> None:
    """Guard the refactor of put() onto the shared atomic-write helper."""
    store = _store(tmp_path)
    data = b"synthetic-image-bytes"
    first = store.put(data, ext="png", mime="image/png")
    second = store.put(data, ext="png", mime="image/png")
    assert first.media_id == second.media_id == MEDIA_ID
    assert first.path == second.path
    assert first.path.read_bytes() == data
    assert first.byte_size == len(data)
    assert [p for p in (tmp_path / "media").rglob("*") if p.is_file()] == [first.path]


# --- Thumbnail variants -----------------------------------------------------
# The UI renders 96 px tiles; serving originals for those pushes several MB
# over the network per answer. Variants are derived data: rendered on first
# request, never during ingest, so they cost no re-ingest and no version bump.


def _png(width: int, height: int, mode: str = "RGB") -> bytes:
    """A decodable PNG of the requested size."""
    import io

    from PIL import Image

    # Half-transparent, not fully opaque: an alpha channel that carries no
    # information is one WebP may legitimately drop, which would make the
    # transparency test pass or fail for the wrong reason.
    fill = (10, 60, 120, 128) if mode == "RGBA" else (10, 60, 120)
    buffer = io.BytesIO()
    Image.new(mode, (width, height), fill).save(buffer, format="PNG")
    return buffer.getvalue()


def _dimensions(path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as im:
        return im.width, im.height


def test_variant_is_rendered_once_and_reused(tmp_path) -> None:
    store = _store(tmp_path)
    record = store.put(_png(1200, 900), ext="png")

    first = store.ensure_variant(record.media_id, 256)
    assert first is not None
    assert first.name.endswith(".w256.webp")
    assert _dimensions(first)[0] == 256

    mtime = first.stat().st_mtime_ns
    again = store.ensure_variant(record.media_id, 256)
    assert again == first
    assert again.stat().st_mtime_ns == mtime, "a cached variant must not re-render"


def test_variant_preserves_the_aspect_ratio(tmp_path) -> None:
    store = _store(tmp_path)
    record = store.put(_png(1200, 300), ext="png")

    variant = store.ensure_variant(record.media_id, 256)

    assert _dimensions(variant) == (256, 64)


def test_variant_is_much_smaller_than_the_original(tmp_path) -> None:
    """The entire point: bytes on the wire, not pixels the tile cannot show."""
    store = _store(tmp_path)
    original = _png(2000, 2000)
    record = store.put(original, ext="png")

    variant = store.ensure_variant(record.media_id, 256)

    assert variant.stat().st_size < len(original) / 4


def test_alpha_survives_the_variant(tmp_path) -> None:
    from PIL import Image

    store = _store(tmp_path)
    record = store.put(_png(800, 600, mode="RGBA"), ext="png")

    variant = store.ensure_variant(record.media_id, 256)

    with Image.open(variant) as im:
        assert im.mode in ("RGBA", "LA", "P"), "a transparent screenshot must not go opaque"


def test_unknown_width_falls_back_to_the_original(tmp_path) -> None:
    """A stray ?w= must not create a store entry, nor fail the request."""
    store = _store(tmp_path)
    record = store.put(_png(1200, 900), ext="png")

    assert store.ensure_variant(record.media_id, 999) is None
    assert not list(store.root.rglob("*.w999.*"))


def test_vector_and_animation_formats_get_no_variant(tmp_path) -> None:
    store = _store(tmp_path)
    svg = store.put(b'<svg xmlns="http://www.w3.org/2000/svg" width="900"/>', ext="svg")
    gif = store.put(_gif_bytes(), ext="gif")

    assert store.ensure_variant(svg.media_id, 256) is None
    assert store.ensure_variant(gif.media_id, 256) is None


def _gif_bytes() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("P", (900, 600)).save(buffer, format="GIF")
    return buffer.getvalue()


def test_a_source_narrower_than_the_target_is_left_alone(tmp_path) -> None:
    store = _store(tmp_path)
    record = store.put(_png(120, 90), ext="png")

    assert store.ensure_variant(record.media_id, 256) is None, (
        "upscaling costs bytes and gains nothing"
    )


def test_unknown_media_id_yields_no_variant(tmp_path) -> None:
    assert _store(tmp_path).ensure_variant("f" * 64, 256) is None


def test_the_pixel_guard_applies_to_the_thumbnail_render(tmp_path) -> None:
    """Rendering decodes the whole original, so the endpoint needs the guard too.

    The store can still hold images from before the pixel guard existed;
    without this, GET /media/{id}?w=256 would be the way to make the SERVER
    decode them.
    """
    store = _store(tmp_path)
    record = store.put(_png(1200, 900), ext="png")

    assert store.ensure_variant(record.media_id, 256, max_pixels=1000) is None
    assert store.ensure_variant(record.media_id, 256, max_pixels=2_000_000) is not None


def test_variants_do_not_shadow_the_original(tmp_path) -> None:
    """find() must keep returning the bytes, never a derived render."""
    store = _store(tmp_path)
    record = store.put(_png(1200, 900), ext="png")
    store.ensure_variant(record.media_id, 256)

    assert store.find(record.media_id) == record.path


# --- Path confinement (#220) ------------------------------------------------
# The media routes check the id before they call the store, but the store must
# not depend on that: an id is a lowercase sha256 hex digest or it is nothing.
# Every store below sits two levels deep (tmp_path/outer/media), so an id of
# "../secret" would resolve to tmp_path/secret.* without the store's own check.


def _nested_store(tmp_path) -> MediaStore:
    return MediaStore(tmp_path / "outer" / "media")


def test_is_media_id_accepts_only_a_lowercase_sha256_hex_digest() -> None:
    from polder_sdk.mediastore import is_media_id

    assert is_media_id(MEDIA_ID)
    assert not is_media_id(MEDIA_ID + "\n"), "a trailing newline must not pass"
    assert not is_media_id(MEDIA_ID.upper())
    assert not is_media_id(MEDIA_ID[:-1])
    assert not is_media_id(MEDIA_ID + "0")
    assert not is_media_id("../" + MEDIA_ID[3:])
    assert not is_media_id("")


def test_find_refuses_a_traversal_id(tmp_path) -> None:
    store = _nested_store(tmp_path)
    (tmp_path / "secret.png").write_bytes(b"outside the store")

    assert store.find("../secret") is None


def test_get_ocr_refuses_a_traversal_id(tmp_path) -> None:
    store = _nested_store(tmp_path)
    (tmp_path / f"secret{OCR_SIDECAR_SUFFIX}").write_bytes(b"\nsecret text")

    assert store.get_ocr("../secret") is None


def test_put_ocr_refuses_a_traversal_id_and_writes_nothing(tmp_path) -> None:
    store = _nested_store(tmp_path)

    with pytest.raises(ValueError, match="not a media id"):
        store.put_ocr("../secret", "text")
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_a_trailing_newline_is_not_a_media_id(tmp_path) -> None:
    store = _nested_store(tmp_path)
    record = store.put(b"synthetic-image-bytes", ext="png")
    store.put_ocr(record.media_id, "text")
    padded = record.media_id + "\n"

    assert store.find(padded) is None
    assert store.get_ocr(padded) is None
    assert store.ensure_variant(padded, 256) is None
    with pytest.raises(ValueError, match="not a media id"):
        store.put_ocr(padded, "text")


def test_ensure_variant_with_a_traversal_id_writes_nothing_outside(tmp_path) -> None:
    store = _nested_store(tmp_path)
    (tmp_path / "secret.png").write_bytes(_png(1200, 900))

    assert store.ensure_variant("../secret", 256) is None
    assert list(tmp_path.rglob("*.webp")) == []


def test_variant_path_refuses_an_invalid_id(tmp_path) -> None:
    with pytest.raises(ValueError, match="not a media id"):
        _nested_store(tmp_path).variant_path("../secret", 256)


def test_a_symlinked_root_still_serves_its_media(tmp_path) -> None:
    """The root is resolved too, so a store behind a symlink keeps working."""
    real = tmp_path / "real-media"
    real.mkdir()
    link = tmp_path / "linked-media"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not permitted here")

    store = MediaStore(link)
    record = store.put(b"synthetic-image-bytes", ext="png")
    store.put_ocr(record.media_id, "text")

    found = store.find(record.media_id)
    assert found is not None
    assert found.read_bytes() == b"synthetic-image-bytes"
    assert store.get_ocr(record.media_id) == "text"
    assert (real / MEDIA_ID[:2] / f"{MEDIA_ID}.png").is_file()


def test_a_shard_symlinked_out_of_the_root_is_refused(tmp_path) -> None:
    """A valid id whose shard directory leads outside the root is still refused."""
    data = b"synthetic-image-bytes"
    media_id = hashlib.sha256(data).hexdigest()
    store = _nested_store(tmp_path)
    store.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / f"{media_id}.png").write_bytes(data)
    (outside / f"{media_id}{OCR_SIDECAR_SUFFIX}").write_bytes(b"\nsecret text")
    try:
        (store.root / media_id[:2]).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not permitted here")

    assert store.find(media_id) is None
    assert store.get_ocr(media_id) is None
    with pytest.raises(ValueError, match="leaves the store root"):
        store.put(data, ext="gif")
    assert not (outside / f"{media_id}.gif").exists()


@pytest.mark.parametrize("ext", ["png/../x", "png\\..\\x", "png:s", "", ".", "p g", "a" * 11])
def test_put_refuses_an_extension_that_is_not_plain(tmp_path, ext) -> None:
    store = _nested_store(tmp_path)

    with pytest.raises(ValueError, match="not a plain file extension"):
        store.put(b"synthetic-image-bytes", ext=ext)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_put_still_normalizes_case_and_a_leading_dot(tmp_path) -> None:
    record = MediaStore(tmp_path).put(b"synthetic-image-bytes", ext=".PNG")

    assert record.ext == "png"
    assert record.path.name == f"{record.media_id}.png"
