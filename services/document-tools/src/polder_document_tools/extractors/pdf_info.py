"""PDF facts extractor: page count, document information, and whether text can be extracted.

Deterministic and offline, with no model and no heuristics: it reads the document information
dictionary (title, author, creation and modification dates), the page count the page tree
declares, and the text layer of the first ``max_pages`` pages (whether there is one, and how many
words it holds).

* :data:`EXTRACTION_VERSION` is an audit-trail value that travels with every result. Bump it
  whenever a change makes the extractor return something else for the same PDF.
* Limits come from :class:`~polder_document_tools.config.DocumentToolsSettings`: only the first
  ``max_pages`` pages are read, so the word count covers ``pagesRead`` pages.
* Values taken from the document (title, author) are data: they are cut to
  :data:`MAX_TEXT_CHARS` characters and never logged.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pdfminer.pdftypes import resolve1
from pdfplumber.pdf import PDF

from polder_document_tools.config import get_settings
from polder_document_tools.extractors.pdf_pages import open_pdf, walk_pages

EXTRACTION_VERSION = 1

# Longest title or author the result carries; the rest is cut off. A safety bound on what a
# crafted PDF can push into a chat message, not a tuning value.
MAX_TEXT_CHARS = 500

# A PDF date (ISO 32000-1, 7.9.4): D:YYYYMMDDHHmmSSOHH'mm', every part after the year optional.
_PDF_DATE = re.compile(
    r"^(?:D:)?(?P<year>\d{4})(?P<month>\d{2})?(?P<day>\d{2})?"
    r"(?P<hour>\d{2})?(?P<minute>\d{2})?(?P<second>\d{2})?"
    r"(?:(?P<zulu>Z)|(?P<sign>[+-])(?P<tzh>\d{2})'?(?P<tzm>\d{2})?'?)?"
)
# The largest page count the result reports. /Count is set by whoever made the file, and a
# browser cannot show a larger integer exactly; above it the count is unknown.
MAX_DECLARED_PAGES = 2**53 - 1


def pdf_date_to_iso(value: object) -> str | None:
    """An ISO 8601 date-time for a PDF date string, or None when it does not parse.

    Without a time zone the result has no offset (local time of the author's machine); a date
    without a time keeps midnight.
    """
    if not isinstance(value, str):
        return None
    match = _PDF_DATE.match(value.strip())
    if match is None:
        return None
    parts = match.groupdict()
    tz: timezone | None = None
    try:
        if parts["zulu"]:
            tz = UTC
        elif parts["sign"]:
            offset = timedelta(hours=int(parts["tzh"]), minutes=int(parts["tzm"] or 0))
            tz = timezone(-offset if parts["sign"] == "-" else offset)
        moment = datetime(
            int(parts["year"]),
            int(parts["month"] or 1),
            int(parts["day"] or 1),
            int(parts["hour"] or 0),
            int(parts["minute"] or 0),
            int(parts["second"] or 0),
            tzinfo=tz,
        )
    except ValueError:  # out-of-range parts, e.g. month 13 or a 24-hour offset
        return None
    return moment.isoformat()


def info_text(value: object) -> str | None:
    """A document-information string, cleaned and cut to size.

    Control characters (C0, DEL, C1) and format characters (bidi overrides, zero-width
    characters) become spaces, so a crafted title cannot reorder or hide what the card shows.
    """
    if not isinstance(value, str):
        return None
    cleaned = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in value)
    text = " ".join(cleaned.split())
    return text[:MAX_TEXT_CHARS] or None


def declared_page_count(pdf: PDF) -> int | None:
    """The page count of the page-tree root (``/Count``), without walking the tree."""
    try:
        pages = resolve1(pdf.doc.catalog.get("Pages"))
        count = resolve1(pages.get("Count")) if isinstance(pages, dict) else None
    except Exception:  # a broken catalog only costs the page count
        return None
    if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= MAX_DECLARED_PAGES:
        return count
    return None


def run_pdf_info(pdf_path: Path, *, max_pages: int | None = None) -> dict[str, Any]:
    """Read the facts of a PDF and return them as plain data.

    The result has the keys ``payload`` (``page_count``, ``title``, ``author``, ``created``,
    ``modified``, ``has_text_layer``, ``word_count``, ``pages_read``), ``best_confidence``,
    ``evidence`` (always empty: every value is read, not inferred), and ``extraction_version``.

    ``max_pages`` defaults to the setting of that name.
    """
    if max_pages is None:
        max_pages = get_settings().max_pages
    with open_pdf(pdf_path) as pdf:
        metadata = pdf.metadata
        declared = declared_page_count(pdf)
        pages_read = 0
        word_count = 0
        for page in walk_pages(pdf, max_pages):
            pages_read += 1
            word_count += len(page.extract_words())

    if declared is not None and declared >= pages_read:
        page_count: int | None = declared
    elif pages_read < max_pages:
        # The walk reached the end of the page tree, so it counted every page.
        page_count = pages_read
    else:
        page_count = None

    return {
        "payload": {
            "page_count": page_count,
            "title": info_text(metadata.get("Title")),
            "author": info_text(metadata.get("Author")),
            "created": pdf_date_to_iso(metadata.get("CreationDate")),
            "modified": pdf_date_to_iso(metadata.get("ModDate")),
            "has_text_layer": word_count > 0,
            "word_count": word_count,
            "pages_read": pages_read,
        },
        "best_confidence": 1.0,
        "evidence": [],
        "extraction_version": EXTRACTION_VERSION,
    }
