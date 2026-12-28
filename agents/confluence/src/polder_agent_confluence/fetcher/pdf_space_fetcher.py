"""Fetcher for spaces that the exporter wrote as individual PDFs.

Some spaces cannot be exported as Confluence ZIP/XML (no export permission on that space).
The automatic exporter falls back to one PDF per page there::

    exports/20250815/FIN/
    ├── pages.json                                   # [{id, title}, ...]
    └── pdf/0002-Invoice export procedure-10010002.pdf

The difference from the LooseFileFetcher is the identity of the page. Loose files are
indexed as ``local:<file name>`` within one fixed space; here the export supplies the real
Confluence page id (in the file name and in pages.json) and the clean title. That gives a
PDF space exactly the same deep links as an XML space (``resolve_page_url`` builds them at
query time from space_key + title + page_id), and lets ``pages.json`` serve as the
authoritative list for pruning deleted pages.

Text extraction goes through the same ``extract_attachment_text`` as attachments and loose
files: no separate extraction code, so no EXTRACTION_VERSION impact.
"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.base import BaseFetcher
from polder_agent_confluence.fetcher.snapshot import SpaceEntry
from polder_agent_confluence.processor.content_extractor import extract_attachment_text
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION

logger = logging.getLogger("confluence.fetcher.pdf_space")

# 0002-Invoice export procedure-10010002.pdf
#   -> sequence number 0002, title in the middle, page id as the last segment.
PDF_NAME_RE = re.compile(r"^(?P<seq>\d+)-(?P<title>.*)-(?P<page_id>\d+)$")

SOURCE = "pdf_export"

# Deliberately NOT content_extractor.MIN_ATTACH_SIZE_BYTES (10 KB): that threshold exists
# to skip icons and thumbnails among attachments. Here every file is a whole page, and a
# short page yields a PDF of a few KB. This lower bound only catches an empty or truncated
# file.
MIN_PDF_SIZE_BYTES: int = 512


@dataclass
class _PdfPage:
    """One PDF that is indexed as a page."""

    path: Path
    page_id: str
    title: str


class PdfSpaceFetcher(BaseFetcher):
    """Indexes the pdf spaces of one export snapshot."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        spaces: list[SpaceEntry],
    ):
        super().__init__(settings, db)
        self.spaces = spaces

    def fetch(self) -> dict[str, int]:
        """Process every pdf space. Returns {space_key: pages_processed}."""
        totals: dict[str, int] = {}
        for space in self.spaces:
            try:
                totals[space.key] = self._process_space(space)
            except Exception as exc:
                logger.error(
                    "PDF space %s failed: %s",
                    space.key,
                    exc,
                    exc_info=True,
                )
                totals[space.key] = 0
                self.failed_sources.append(f"{space.key} (PDF)")
        return totals

    def _process_space(self, space: SpaceEntry) -> int:
        """Index all PDFs of one space. Returns the number of pages."""
        titles = _load_page_titles(space.pages_json())
        pages = self._discover_pages(space, titles)
        if not pages:
            logger.warning(
                "PDF space %s: no usable PDFs in %s — nothing processed, database untouched",
                space.key,
                space.pdf_dir(),
            )
            return 0

        self.db.upsert_space(space.key, name=space.name, source=SOURCE)
        self.db.set_space_export(space.key, "")  # its pages no longer come from an XML export

        # The files have no better date. A page the REST sync stored after it is newer, and stays.
        newest = max(page.path.stat().st_mtime for page in pages)
        exported_at = datetime.fromtimestamp(newest, UTC)
        indexed: list[str] = []
        for page in pages:
            if self._process_pdf(page, space.key, exported_at):
                indexed.append(page.page_id)

        if not indexed:
            logger.warning(
                "PDF space %s: none of the %d PDFs yielded text — not pruned",
                space.key,
                len(pages),
            )
            return 0

        # The export is the whole truth about this space, just like an XML export:
        # everything the database still knows and pages.json does not was deleted in
        # Confluence. Prune on the PDFs that are there, not on pages.json or on what gave text,
        # so a PDF that yielded no text keeps its existing row instead of being wiped.
        removed = self.db.prune_pages(
            space.key, [page.page_id for page in pages], as_of=exported_at
        )
        if removed:
            logger.info(
                "PDF space %s: %d stale page(s) removed",
                space.key,
                removed,
            )

        logger.info(
            "PDF space %s done | pages=%d | source=%s",
            space.key,
            len(indexed),
            space.pdf_dir(),
        )
        return len(indexed)

    def _discover_pages(
        self,
        space: SpaceEntry,
        titles: dict[str, str],
    ) -> list[_PdfPage]:
        """Match each PDF to a page id and title."""
        pdf_dir = space.pdf_dir()
        if not pdf_dir.is_dir():
            logger.warning(
                "PDF space %s: directory %s is missing",
                space.key,
                pdf_dir,
            )
            return []

        pages: list[_PdfPage] = []
        for path in sorted(pdf_dir.glob("*.pdf")):
            if path.stat().st_size < MIN_PDF_SIZE_BYTES:
                logger.warning(
                    "PDF of %d bytes is empty or truncated, skipped | %s",
                    path.stat().st_size,
                    path.name,
                )
                continue
            parsed = _parse_pdf_name(path)
            if parsed is None:
                logger.warning(
                    "PDF name does not follow the pattern <nr>-<title>-<pageId>.pdf, skipped | %s",
                    path.name,
                )
                continue
            page_id, title_from_name = parsed
            pages.append(
                _PdfPage(
                    path=path,
                    page_id=page_id,
                    # pages.json wins: that is the title as Confluence knows it, without
                    # the characters the exporter had to strip from a file name.
                    title=titles.get(page_id) or title_from_name,
                )
            )

        unmatched = [p.page_id for p in pages if p.page_id not in titles]
        if titles and unmatched:
            logger.warning(
                "PDF space %s: %d PDF(s) without a row in pages.json (%s) — "
                "title taken from the file name",
                space.key,
                len(unmatched),
                ", ".join(unmatched[:5]),
            )
        return pages

    def _process_pdf(self, page: _PdfPage, space_key: str, exported_at: datetime) -> bool:
        """Extract text from one PDF and upsert it as a page."""
        extracted = extract_attachment_text(
            str(page.path),
            "",
            page.path.name,
            max_pixels=self.settings.media.max_pixels,
            ocr_languages=self.settings.ocr.languages,
        )
        if not extracted.strip():
            logger.warning(
                "No text from %s (page_id=%s) — skipped",
                page.path.name,
                page.page_id,
            )
            return False

        self.db.upsert_page(
            space_key=space_key,
            page_id=page.page_id,
            title=page.title,
            full_text=extracted,
            extraction_version=EXTRACTION_VERSION,
            source=SOURCE,
            as_of=exported_at,
        )
        logger.info(
            "PDF page indexed | %s | space=%s | page_id=%s | chars=%d",
            page.title,
            space_key,
            page.page_id,
            len(extracted),
        )
        return True


# --- Module-level helpers ---


def _parse_pdf_name(path: Path) -> tuple[str, str] | None:
    """Extract (page_id, title) from an exported PDF file name."""
    match = PDF_NAME_RE.match(path.stem)
    if not match:
        return None
    title = match.group("title").strip()
    return match.group("page_id"), title or path.stem


def _load_page_titles(pages_json: Path) -> dict[str, str]:
    """Read pages.json as {page_id: title}; an empty dict if it is missing.

    A missing or broken pages.json is not a blocker; the file names carry the same
    information. It does warn, though, because the titles from pages.json are cleaner.
    """
    if not pages_json.is_file():
        logger.warning("No %s found — titles taken from file names", pages_json)
        return {}
    try:
        with open(pages_json, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Cannot read %s (%s) — titles taken from file names", pages_json, exc)
        return {}
    if not isinstance(data, list):
        logger.warning("%s does not contain a list — titles taken from file names", pages_json)
        return {}

    titles: dict[str, str] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        page_id = str(row.get("id") or "").strip()
        title = str(row.get("title") or "").strip()
        if page_id and title:
            titles[page_id] = title
    return titles
