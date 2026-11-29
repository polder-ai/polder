"""Tests for the image markers injected before the markdown conversion.

All HTML fixtures are synthetic strings built inside the test; no Confluence
export is ever read.
"""

from __future__ import annotations

from polder_agent_confluence.processor.content_extractor import (
    IMAGE_MARKER_RE,
    build_image_marker,
    extract_page_text,
    inject_image_markers,
)

_STORAGE_HTML = (
    "<p>Go to File &gt; Options.</p>"
    '<p><ac:image ac:height="250">'
    '<ri:attachment ri:filename="signature.png" />'
    "</ac:image></p>"
    "<p>Then click Save.</p>"
)


def _lookup(**entries) -> dict[str, dict]:
    return {name: dict(entry) for name, entry in entries.items()}


def test_build_marker_without_ocr_omits_separator() -> None:
    assert build_image_marker("foo.png") == "[image: foo.png]"


def test_build_marker_collapses_newlines_and_truncates() -> None:
    marker = build_image_marker("foo.png", "line one\nline two\n\n" + "x" * 400)
    assert marker.startswith("[image: foo.png — line one line two ")
    assert "\n" not in marker
    # 200-char excerpt cap.
    excerpt = marker[len("[image: foo.png — ") : -1]
    assert len(excerpt) == 200


def test_storage_image_becomes_marker_in_page_text() -> None:
    lookup = _lookup(
        **{
            "signature.png": {
                "media_id": "a" * 64,
                "file_name": "signature.png",
                "ocr_excerpt": "Configure signature in the mail client",
            },
        }
    )

    text = extract_page_text(_STORAGE_HTML, lookup)

    assert "[image: signature.png — Configure signature in the mail client]" in text
    # The marker sits between the surrounding paragraphs, not appended at the end.
    assert text.index("File") < text.index("[image:") < text.index("Save")


def test_marker_regex_recovers_the_file_name() -> None:
    text = extract_page_text(
        _STORAGE_HTML,
        _lookup(
            **{
                "signature.png": {"media_id": "b" * 64, "ocr_excerpt": "Mail — settings"},
            }
        ),
    )
    names = [m.group("name") for m in IMAGE_MARKER_RE.finditer(text)]
    assert names == ["signature.png"]


def test_marker_without_ocr_still_names_the_file() -> None:
    text = extract_page_text(
        _STORAGE_HTML,
        _lookup(
            **{
                "signature.png": {"media_id": "c" * 64, "ocr_excerpt": ""},
            }
        ),
    )
    assert "[image: signature.png]" in text
    assert [m.group("name") for m in IMAGE_MARKER_RE.finditer(text)] == ["signature.png"]


def test_unknown_storage_image_is_dropped_as_before() -> None:
    text = extract_page_text(
        _STORAGE_HTML,
        _lookup(
            **{
                "something-else.png": {"media_id": "d" * 64, "ocr_excerpt": "x"},
            }
        ),
    )
    assert "[image:" not in text
    assert "Save" in text


def test_empty_lookup_keeps_legacy_behaviour() -> None:
    assert extract_page_text(_STORAGE_HTML) == extract_page_text(_STORAGE_HTML, {})
    assert "[image:" not in extract_page_text(_STORAGE_HTML, None)


def test_html_export_img_tag_matches_on_basename() -> None:
    html = '<p>Before</p><p><img src="attachments/12345/screenshot.PNG" alt="x"/></p>'
    lookup = _lookup(
        **{
            "screenshot.png": {
                "media_id": "e" * 64,
                "file_name": "screenshot.png",
                "ocr_excerpt": "Step 3",
            },
        }
    )

    text = extract_page_text(html, lookup)
    assert "[image: screenshot.png — Step 3]" in text
    assert "![" not in text


def test_unknown_img_tag_is_left_untouched() -> None:
    html = '<p><img src="attachments/1/logo.png" alt="logo"/></p>'
    lookup = _lookup(**{"other.png": {"media_id": "f" * 64}})
    assert extract_page_text(html, lookup) == extract_page_text(html)


def test_inject_returns_input_unchanged_without_lookup() -> None:
    assert inject_image_markers(_STORAGE_HTML, {}) == _STORAGE_HTML
