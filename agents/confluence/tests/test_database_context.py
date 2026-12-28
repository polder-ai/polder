"""Storage of page labels and the page hierarchy (document context).

In-memory SQLite; no export is opened.
"""

from __future__ import annotations

import pytest

from polder_agent_confluence.storage.database import Database, compute_text_hash
from polder_sdk.document_context import DocumentContext


def _db() -> Database:
    db = Database(":memory:")
    db.initialize()
    db.upsert_space("HANDBOOK", source="zip")
    return db


def _page(db: Database, page_id: str = "10001") -> int:
    db_id, _ = db.upsert_page(
        space_key="HANDBOOK", page_id=page_id, title="t", full_text="text", extraction_version=3
    )
    return db_id


def test_context_roundtrip() -> None:
    db = _db()
    db.replace_page_context(
        _page(db), labels=["mailclient", "signature"], ancestors=["HANDBOOK", "Mail client"]
    )
    ctx = db.get_context_for_page("HANDBOOK", "10001")
    assert ctx == DocumentContext(
        labels=["mailclient", "signature"], ancestors=["HANDBOOK", "Mail client"]
    )


def test_ancestor_order_survives_the_database() -> None:
    """Root first: otherwise the breadcrumb reads backwards."""
    db = _db()
    db.replace_page_context(_page(db), ancestors=["HANDBOOK", "Mail client", "Email"])
    assert db.get_context_for_page("HANDBOOK", "10001").ancestors == (
        "HANDBOOK",
        "Mail client",
        "Email",
    )


def test_replacing_removes_what_confluence_dropped() -> None:
    db = _db()
    db_id = _page(db)
    db.replace_page_context(db_id, labels=["old", "mailclient"], ancestors=["HANDBOOK"])
    db.replace_page_context(db_id, labels=["mailclient"], ancestors=[])
    ctx = db.get_context_for_page("HANDBOOK", "10001")
    assert ctx.labels == ("mailclient",)
    assert ctx.ancestors == ()


def test_duplicate_and_blank_labels_are_dropped() -> None:
    db = _db()
    db.replace_page_context(_page(db), labels=["mailclient", " mailclient ", "", None])
    assert db.get_context_for_page("HANDBOOK", "10001").labels == ("mailclient",)


def test_an_unknown_page_yields_an_empty_context() -> None:
    assert _db().get_context_for_page("HANDBOOK", "999") == DocumentContext()


def test_pruning_a_page_takes_its_context_with_it() -> None:
    db = _db()
    keep = _page(db, "10001")
    drop = _page(db, "10002")
    db.replace_page_context(keep, labels=["mailclient"], ancestors=["HANDBOOK"])
    db.replace_page_context(drop, labels=["old"], ancestors=["HANDBOOK"])

    db.prune_pages("HANDBOOK", ["10001"])

    conn = db._get_conn()
    assert conn.execute("SELECT COUNT(*) c FROM page_labels").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM page_ancestors").fetchone()["c"] == 1
    assert db.get_context_for_page("HANDBOOK", "10001").labels == ("mailclient",)


def _embedded(db: Database) -> int:
    """A page with a label and an ancestor whose text is in the shard."""
    db_id = _page(db)
    db.replace_page_context(db_id, labels=["mail"], ancestors=["HANDBOOK"])
    db.mark_embedded(db_id, 4, compute_text_hash("text"))
    assert db.get_spaces_needing_embedding(4) == []
    return db_id


@pytest.mark.parametrize(
    ("title", "labels", "ancestors", "again"),
    [
        ("t", ["mail"], ["HANDBOOK"], False),
        ("renamed", ["mail"], ["HANDBOOK"], True),
        ("t", ["mail", "signature"], ["HANDBOOK"], True),
        ("t", [], ["HANDBOOK"], True),
        ("t", ["mail"], ["HANDBOOK", "Mail client"], True),
    ],
)
def test_a_new_title_label_or_ancestor_embeds_the_page_again(
    title: str, labels: list[str], ancestors: list[str], again: bool
) -> None:
    """They are in the header or the record of every chunk, while the text stays the same."""
    db = _db()
    db_id = _embedded(db)

    db.upsert_page("HANDBOOK", "10001", title, "text", 3)
    db.replace_page_context(db_id, labels=labels, ancestors=ancestors)

    assert db.get_spaces_needing_embedding(4) == (["HANDBOOK"] if again else [])


def test_a_renamed_attachment_is_embedded_again() -> None:
    db = _db()
    row = db.upsert_attachment("HANDBOOK", "a1", "text", 3, file_name="old.pdf")
    db.mark_attachment_embedded(row, 4, compute_text_hash("text"))
    db.upsert_attachment("HANDBOOK", "a1", "text", 3, file_name="old.pdf")
    assert db.get_spaces_needing_embedding(4) == []
    db.upsert_attachment("HANDBOOK", "a1", "text", 3, file_name="new.pdf")
    assert db.get_spaces_needing_embedding(4) == ["HANDBOOK"]
