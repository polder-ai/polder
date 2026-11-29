"""Tests for the Jira wiki image-token rewrite.

`!screenshot.png!` and its option variants become
`[<label>: screenshot.png — <ocr excerpt>]` markers so the OCR text of an
attachment is embedded at its original position in the issue text.
"""

from __future__ import annotations

from polder_agent_jira.processor.content_extractor import (
    IMAGE_EXCERPT_CHARS,
    IMAGE_MARKER_LABEL,
    compose_issue_document,
    image_marker,
    jira_wiki_to_text,
    rewrite_image_tokens,
)

M = IMAGE_MARKER_LABEL


def test_the_marker_label_is_the_frozen_corpus_format() -> None:
    """The label is written into every stored full_text and shared with the other agents.

    Changing it changes every hash and every embedded chunk that carries an image, so it
    must only change together with an EXTRACTION_VERSION bump and a re-ingest.
    """
    assert IMAGE_MARKER_LABEL == "image"


def test_plain_token_becomes_marker_with_ocr() -> None:
    out = rewrite_image_tokens(
        "See !message.png! for the failure.",
        {"message.png": "ERROR 500"},
    )
    assert out == f"See [{M}: message.png — ERROR 500] for the failure."


def test_token_with_options_is_rewritten() -> None:
    out = rewrite_image_tokens(
        "!message.png|thumbnail,width=200!",
        {"message.png": "ERROR 500"},
    )
    assert out == f"[{M}: message.png — ERROR 500]"


def test_unknown_file_name_keeps_filename_only_marker() -> None:
    out = rewrite_image_tokens("!unknown.jpg!", {"something-else.png": "text"})
    assert out == f"[{M}: unknown.jpg]"


def test_marker_without_ocr_has_no_dash() -> None:
    assert image_marker("x.png") == f"[{M}: x.png]"
    assert image_marker("x.png", "   ") == f"[{M}: x.png]"


def test_ocr_excerpt_is_flattened_and_capped() -> None:
    ocr = "line one\nline two\t with   spaces " + ("x" * 400)
    marker = image_marker("x.png", ocr)
    body = marker[len(f"[{M}: x.png — ") : -1]
    assert "\n" not in marker
    assert len(body) <= IMAGE_EXCERPT_CHARS
    assert body.startswith("line one line two with spaces")


def test_all_supported_extensions_and_case_insensitivity() -> None:
    for name in ("a.png", "b.JPG", "c.jpeg", "d.gif", "e.WEBP"):
        assert rewrite_image_tokens(f"!{name}!") == f"[{M}: {name}]"


def test_non_image_bang_text_is_left_alone() -> None:
    text = "Careful!! This is 5 != 6 and not an image."
    assert rewrite_image_tokens(text) == text


def test_marker_survives_the_other_wiki_rewrites() -> None:
    """Underscores in file names must not be eaten by the italic rule, nor
    the brackets by the bare-link rule."""
    out = jira_wiki_to_text(
        "h2. Title\n*Bold* and !Screen_Shot_2020_01_02.png|thumbnail! after.",
        {"screen_shot_2020_01_02.png": "Order 4711 failed"},
    )
    assert f"[{M}: Screen_Shot_2020_01_02.png — Order 4711 failed]" in out
    assert "Bold and" in out


def test_compose_issue_document_marks_description_and_comments() -> None:
    issue = {
        "issue_key": "TEST-1",
        "summary": "Error when saving",
        "issue_type": "Bug",
        "status": "Open",
        "description": "See !message.png!.",
        "comments": [
            {"author": "bob", "created": "2026-01-02", "body": "Here too: !message.png!"},
        ],
        "attachments": [
            {"file_name": "message.png", "mime": "image/png"},
            {"file_name": "spec.pdf", "mime": "application/pdf"},
            {"file_name": "no-mime.txt", "mime": ""},
        ],
    }
    doc = compose_issue_document(issue, {"message.png": "ERROR 500"})

    assert doc.count(f"[{M}: message.png — ERROR 500]") == 2
    assert "ATTACHMENTS: message.png (image/png), spec.pdf (application/pdf), no-mime.txt" in doc


def test_compose_issue_document_without_images_is_backwards_compatible() -> None:
    issue = {
        "issue_key": "TEST-2",
        "summary": "No images",
        "description": "See !message.png!.",
        "attachments": [{"file_name": "message.png", "mime": "image/png"}],
    }
    doc = compose_issue_document(issue)
    assert f"[{M}: message.png]" in doc
