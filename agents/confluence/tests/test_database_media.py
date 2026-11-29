"""Tests for the media / media_refs tables and the attachment embed queries.

Uses in-memory SQLite only: no runtime database is opened.
"""

from __future__ import annotations

from polder_agent_confluence.storage.database import Database

_MEDIA_A = "a" * 64
_MEDIA_B = "b" * 64


def _db() -> Database:
    db = Database(":memory:")
    db.initialize()
    return db


def _page(db: Database, space_key: str = "HANDBOOK", page_id: str = "12345") -> int:
    db.upsert_space(space_key, source="zip")
    db_id, _ = db.upsert_page(
        space_key=space_key,
        page_id=page_id,
        title="Set up a signature",
        full_text="[image: shot.png — Outlook]",
        extraction_version=2,
    )
    return db_id


def test_get_media_for_page_returns_linked_images_in_position_order() -> None:
    db = _db()
    _page(db)
    db.upsert_media(_MEDIA_B, "png", "image/png", 9000, 800, 600, ocr_text="second")
    db.upsert_media(_MEDIA_A, "png", "image/png", 8000, 640, 480, ocr_text="first")
    db.upsert_media_ref(_MEDIA_B, "page", "12345", "b.png", position=1)
    db.upsert_media_ref(_MEDIA_A, "page", "12345", "a.png", position=0)

    rows = db.get_media_for_page("HANDBOOK", "12345")

    assert [r["file_name"] for r in rows] == ["a.png", "b.png"]
    assert rows[0]["media_id"] == _MEDIA_A
    assert rows[0]["mime"] == "image/png"
    assert rows[0]["width"] == 640
    assert rows[0]["ocr_text"] == "first"


def test_get_media_for_page_is_scoped_to_the_space() -> None:
    db = _db()
    _page(db, space_key="HANDBOOK", page_id="12345")
    db.upsert_media(_MEDIA_A, "png", "image/png", 8000, 640, 480)
    db.upsert_media_ref(_MEDIA_A, "page", "12345", "a.png", position=0)

    assert db.get_media_for_page("HANDBOOK", "12345")
    assert db.get_media_for_page("HR", "12345") == []


def test_upsert_media_is_idempotent_and_keeps_existing_ocr() -> None:
    db = _db()
    db.upsert_media(_MEDIA_A, "png", "image/png", 8000, 640, 480, ocr_text="found text")
    db.upsert_media(_MEDIA_A, "png", "image/png", 8000, 640, 480, ocr_text="")

    conn = db._get_conn()
    rows = conn.execute("SELECT ocr_text FROM media WHERE media_id = ?", (_MEDIA_A,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["ocr_text"] == "found text"


def test_upsert_media_ref_is_idempotent() -> None:
    db = _db()
    db.upsert_media(_MEDIA_A, "png", "image/png", 8000, 640, 480)
    db.upsert_media_ref(_MEDIA_A, "page", "12345", "a.png", position=0)
    db.upsert_media_ref(_MEDIA_A, "page", "12345", "a.png", position=3)

    conn = db._get_conn()
    rows = conn.execute("SELECT position FROM media_refs").fetchall()
    assert len(rows) == 1
    assert rows[0]["position"] == 3


def test_get_media_mime_returns_none_for_unknown_id() -> None:
    db = _db()
    assert db.get_media_mime(_MEDIA_A) is None
    db.upsert_media(_MEDIA_A, "webp", "image/webp", 8000, 640, 480)
    assert db.get_media_mime(_MEDIA_A) == "image/webp"


def test_attachment_embed_queries_only_return_document_attachments() -> None:
    db = _db()
    page_db_id = _page(db)
    db.upsert_attachment(
        space_key="HANDBOOK",
        attachment_id="att-1",
        full_text="Manual text",
        extraction_version=2,
        file_name="manual.pdf",
        content_type="application/pdf",
        page_id_fk=page_db_id,
    )
    db.upsert_attachment(
        space_key="HANDBOOK",
        attachment_id="att-2",
        full_text="OCR of a screenshot",
        extraction_version=2,
        file_name="shot.png",
        content_type="image/png",
        page_id_fk=page_db_id,
    )
    db.upsert_attachment(
        space_key="HANDBOOK",
        attachment_id="att-3",
        full_text="   ",
        extraction_version=2,
        file_name="empty.docx",
        content_type="",
        page_id_fk=page_db_id,
    )

    dirty = db.get_attachments_to_embed_for_space("HANDBOOK", 1)
    assert [a["file_name"] for a in dirty] == ["manual.pdf"]
    # Parent page id travels along so the doc can deep-link to the page.
    assert dirty[0]["page_id"] == "12345"

    assert [a["file_name"] for a in db.get_attachments_with_text_for_space("HANDBOOK")] == [
        "manual.pdf",
    ]


def test_mark_attachment_embedded_clears_the_dirty_flag() -> None:
    db = _db()
    page_db_id = _page(db)
    db.upsert_attachment(
        space_key="HANDBOOK",
        attachment_id="att-1",
        full_text="Manual text",
        extraction_version=2,
        file_name="manual.pdf",
        content_type="application/pdf",
        page_id_fk=page_db_id,
    )
    att = db.get_attachments_to_embed_for_space("HANDBOOK", 1)[0]

    from polder_agent_confluence.storage.database import compute_text_hash

    db.mark_attachment_embedded(att["id"], 1, compute_text_hash(att["full_text"]))

    assert db.get_attachments_to_embed_for_space("HANDBOOK", 1) == []
    # A version bump makes it dirty again.
    assert len(db.get_attachments_to_embed_for_space("HANDBOOK", 2)) == 1


def test_spaces_needing_embedding_includes_attachment_only_dirt() -> None:
    db = _db()
    page_db_id = _page(db)
    from polder_agent_confluence.storage.database import compute_text_hash

    page = db.get_pages_with_text_for_space("HANDBOOK")[0]
    db.mark_embedded(page_db_id, 1, compute_text_hash(page["full_text"]))
    assert db.get_spaces_needing_embedding(1) == []

    db.upsert_attachment(
        space_key="HANDBOOK",
        attachment_id="att-1",
        full_text="Manual text",
        extraction_version=2,
        file_name="manual.pdf",
        content_type="application/pdf",
        page_id_fk=page_db_id,
    )
    assert db.get_spaces_needing_embedding(1) == ["HANDBOOK"]
