"""Tests for the spaces that the exporter wrote as individual PDFs.

The difference from the LooseFileFetcher is the identity: here the export supplies the
real Confluence page id (in the file name and in pages.json) and the clean title, which
gives a PDF space the same deep links and the same pruning as an XML space.

PDF text extraction is stubbed: the tests run without poppler or Tesseract, and no real
export is ever opened.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher import pdf_space_fetcher as pdf_mod
from polder_agent_confluence.fetcher.pdf_space_fetcher import PdfSpaceFetcher
from polder_agent_confluence.fetcher.snapshot import find_snapshot
from polder_agent_confluence.storage.database import Database

_FILLER = b"%PDF-1.4" + b"x" * 20_000


def _manifest(root: Path, spaces: list[dict]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps({"base_url": "https://wiki.example.test", "spaces": spaces}),
        encoding="utf-8",
    )


def _space_row(
    key: str, method: str, *, name: str = "", status: str = "ok", files: int = 1
) -> dict:
    return {
        "key": key,
        "name": name or key,
        "method": method,
        "status": status,
        "files": files,
        "errors": [],
        "notes": [],
    }


def _write_pdf_space(
    space_dir: Path, pages: list[tuple[str, str]], *, with_pages_json: bool = True
) -> None:
    """Lay out a pdf space: pdf/<nr>-<title>-<id>.pdf plus pages.json."""
    pdf_dir = space_dir / "pdf"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    for index, (page_id, title) in enumerate(pages, start=1):
        (pdf_dir / f"{index:04d}-{title}-{page_id}.pdf").write_bytes(_FILLER)
    if with_pages_json:
        (space_dir / "pages.json").write_text(
            json.dumps([{"id": pid, "title": title} for pid, title in pages]),
            encoding="utf-8",
        )


def _db() -> Database:
    db = Database(":memory:")
    db.initialize()
    return db


@pytest.fixture
def stub_extraction(monkeypatch):
    """Replace the PDF text extraction; tests run without poppler/Tesseract."""

    def _fake(path: str, _content_type: str, file_name: str, **_kwargs) -> str:
        if "blank" in file_name:
            return "   "
        return f"text from {file_name}"

    monkeypatch.setattr(pdf_mod, "extract_attachment_text", _fake)


def _run_pdf(tmp_path: Path, db: Database, pages, **kwargs) -> dict[str, int]:
    exports = tmp_path / "exports"
    root = exports / "20250815"
    _manifest(root, [_space_row("FIN", "pdf", name="Finance Procedures", files=len(pages))])
    _write_pdf_space(root / "FIN", pages, **kwargs)
    snapshot = find_snapshot(exports)
    return PdfSpaceFetcher(Settings(), db, snapshot.pdf_spaces()).fetch()


def test_pdf_pages_get_the_real_page_id_and_title(tmp_path: Path, stub_extraction) -> None:
    db = _db()
    totals = _run_pdf(
        tmp_path,
        db,
        [("10010001", "Expense Policy Overview"), ("10010002", "Invoice export procedure")],
    )

    assert totals == {"FIN": 2}
    rows = (
        db._get_conn()
        .execute("SELECT page_id, title, source FROM pages ORDER BY page_id")
        .fetchall()
    )
    assert [r["page_id"] for r in rows] == ["10010001", "10010002"]
    # The title comes from pages.json, not from the file name with its sequence number.
    assert rows[0]["title"] == "Expense Policy Overview"
    assert rows[0]["source"] == "pdf_export"
    # A numeric page id + title + space is exactly what resolve_page_url needs
    # for a clickable Confluence link.
    assert rows[0]["page_id"].isdigit()


def test_the_space_name_from_the_manifest_lands_in_the_database(
    tmp_path: Path,
    stub_extraction,
) -> None:
    db = _db()
    _run_pdf(tmp_path, db, [("10010001", "Overview")])
    row = db._get_conn().execute("SELECT name FROM spaces WHERE space_key = 'FIN'").fetchone()
    assert row["name"] == "Finance Procedures"


def test_titles_fall_back_to_the_filename_without_pages_json(
    tmp_path: Path,
    stub_extraction,
) -> None:
    db = _db()
    totals = _run_pdf(tmp_path, db, [("10010001", "Naming conventions")], with_pages_json=False)

    assert totals == {"FIN": 1}
    row = db._get_conn().execute("SELECT page_id, title FROM pages").fetchone()
    assert row["page_id"] == "10010001"
    assert row["title"] == "Naming conventions"


def test_pages_dropped_from_the_export_are_pruned(tmp_path: Path, stub_extraction) -> None:
    db = _db()
    db.upsert_space("FIN", source="pdf_export")
    # A leftover from the old LooseFileFetcher identity plus a really deleted
    # page: both must be gone after a fresh export.
    for page_id in ("local:standards.pdf", "10019999"):
        db.upsert_page(
            space_key="FIN",
            page_id=page_id,
            title="old",
            full_text="old text",
            extraction_version=2,
        )

    _run_pdf(tmp_path, db, [("10010001", "Overview")])

    left = [r["page_id"] for r in db._get_conn().execute("SELECT page_id FROM pages").fetchall()]
    assert left == ["10010001"]


def test_a_pdf_that_yields_no_text_keeps_its_page(tmp_path: Path, stub_extraction) -> None:
    """The page is still in the export: one failed extraction must not remove it from search."""
    db = _db()
    _run_pdf(tmp_path, db, [("10010001", "Overview"), ("10010002", "Rules")])

    (tmp_path / "exports" / "20250815" / "FIN" / "pdf" / "0002-Rules-10010002.pdf").unlink()
    _run_pdf(tmp_path, db, [("10010001", "Overview"), ("10010002", "blank")])

    rows = db._get_conn().execute("SELECT page_id, full_text FROM pages ORDER BY page_id")
    assert [tuple(r) for r in rows] == [
        ("10010001", "text from 0001-Overview-10010001.pdf"),
        ("10010002", "text from 0002-Rules-10010002.pdf"),
    ]


def test_a_space_without_extractable_text_is_never_pruned(
    tmp_path: Path,
    stub_extraction,
    caplog,
) -> None:
    """A PDF space that yields nothing must not wipe the existing rows."""
    db = _db()
    db.upsert_space("FIN", source="pdf_export")
    db.upsert_page(
        space_key="FIN",
        page_id="10010001",
        title="Overview",
        full_text="existing text",
        extraction_version=2,
    )

    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.pdf_space"):
        totals = _run_pdf(tmp_path, db, [("10010009", "blank document")])

    assert totals == {"FIN": 0}
    left = [r["page_id"] for r in db._get_conn().execute("SELECT page_id FROM pages").fetchall()]
    assert left == ["10010001"]
    assert any("not pruned" in r.getMessage() for r in caplog.records)


def test_short_pages_below_the_attachment_threshold_are_kept(
    tmp_path: Path,
    stub_extraction,
) -> None:
    """A short page yields a PDF of a few KB, which is not an icon.

    The 10 KB threshold of content_extractor exists to filter thumbnails out of
    attachments; here it would make entire pages disappear.
    """
    exports = tmp_path / "exports"
    root = exports / "20250815"
    _manifest(root, [_space_row("FIN", "pdf")])
    _write_pdf_space(root / "FIN", [("10010001", "Naming conventions")])
    small = root / "FIN" / "pdf" / "0001-Naming conventions-10010001.pdf"
    small.write_bytes(b"%PDF-1.4" + b"x" * 2000)  # 2 KB, like a real export
    assert small.stat().st_size < 10 * 1024

    totals = PdfSpaceFetcher(Settings(), _db(), find_snapshot(exports).pdf_spaces()).fetch()
    assert totals == {"FIN": 1}


def test_an_empty_pdf_is_still_skipped(tmp_path: Path, stub_extraction, caplog) -> None:
    exports = tmp_path / "exports"
    root = exports / "20250815"
    _manifest(root, [_space_row("FIN", "pdf")])
    _write_pdf_space(root / "FIN", [("10010001", "Overview")])
    (root / "FIN" / "pdf" / "0001-Overview-10010001.pdf").write_bytes(b"")

    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.pdf_space"):
        totals = PdfSpaceFetcher(Settings(), _db(), find_snapshot(exports).pdf_spaces()).fetch()

    assert totals == {"FIN": 0}
    assert any("truncated" in r.getMessage() for r in caplog.records)


def test_a_pdf_with_an_unparsable_name_is_skipped(tmp_path: Path, stub_extraction, caplog) -> None:
    exports = tmp_path / "exports"
    root = exports / "20250815"
    _manifest(root, [_space_row("FIN", "pdf", files=2)])
    _write_pdf_space(root / "FIN", [("10010001", "Overview")])
    (root / "FIN" / "pdf" / "manually-added.pdf").write_bytes(_FILLER)

    db = _db()
    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.pdf_space"):
        totals = PdfSpaceFetcher(Settings(), db, find_snapshot(exports).pdf_spaces()).fetch()

    assert totals == {"FIN": 1}
    assert any("pattern" in r.getMessage() for r in caplog.records)


def test_orchestrator_ingests_a_pdf_space_from_a_snapshot(
    tmp_path: Path,
    stub_extraction,
) -> None:
    from polder_agent_confluence.pipeline.orchestrator import Orchestrator

    exports = tmp_path / "exports"
    root = exports / "20250815"
    _manifest(
        root,
        [
            _space_row("FIN", "pdf", name="Finance Procedures", files=1),
            _space_row("IT", "xml", status="error", files=0),
        ],
    )
    _write_pdf_space(root / "FIN", [("10010001", "Expense Policy Overview")])

    settings = Settings()
    settings.media.dir = str(tmp_path / "media")
    settings.loose_files.enabled = False

    db = _db()
    result = Orchestrator(settings, db, project_root=tmp_path).run(exports_dir=exports)

    assert result.status == "ok"
    assert result.pages_ingested == 1
    assert result.spaces_touched == ["FIN"]
    # The failed space was skipped, not processed and therefore not pruned.
    assert result.sources_missing is False


def test_a_page_the_rest_sync_stored_after_the_export_stays(
    tmp_path: Path, stub_extraction
) -> None:
    db = _db()
    _run_pdf(tmp_path, db, [("10010001", "Overview"), ("10010002", "Rules")])
    for page_id in ("10010001", "10010003"):
        db.upsert_page("FIN", page_id, "Synced", "text from the API", 6, source="api")
    later = "2999-01-01T00:00:00+00:00"  # than the PDF files
    db._get_conn().execute("UPDATE pages SET ingested_at = ? WHERE source = 'api'", (later,))

    _run_pdf(tmp_path, db, [("10010001", "Overview"), ("10010002", "Rules")])

    rows = db._get_conn().execute("SELECT page_id, title FROM pages ORDER BY page_id")
    assert [tuple(r) for r in rows] == [
        ("10010001", "Synced"),
        ("10010002", "Rules"),
        ("10010003", "Synced"),
    ]
