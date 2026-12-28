"""Parser registry: extension -> text extractor, gated by config.

Each parser produces plain ``full_text`` with section prefixes (page numbers,
sheet names) that aid both retrieval and source attribution. Parser VERSIONS
live in polder_agent_filesystem.pipeline.versioning (PARSER_VERSIONS); this
module only holds the implementations. Adding a new file type = parser function
here + registry entry + config toggle + version constant.

Magic-byte sniffing guards against renamed files (a .pdf that is really a
zip/docx is rejected rather than mis-parsed).

Legacy .doc (Word 97+) and .xls are read by the built-in readers in
processor/legacy_office.py: no LibreOffice, text and numbers only, no images.
LibreOffice pre-conversion (which does harvest images) runs only when
``parsers.<ext>.method`` is ``"libreoffice"``, ``parsers.libreoffice_path`` passes the checks
of :func:`polder_sdk.libreoffice.check_binary`, and this computer can block LibreOffice's
network access (:func:`polder_sdk.libreoffice.confine`, ADR 0022); only a private copy that is
a real Word 97 or Excel compound file reaches it. A failed conversion falls back to the built-in
reader.

Headings and tables keep their shape in ``full_text``, so a chunk can carry the path
of headings above it and a figure stays in its column:

- a Word heading and a PDF bookmark become a line ``#`` to ``######``; an HTML heading
  keeps its ``[h1]`` to ``[h4]`` and starts a new block. Nothing is a heading because
  of its font size;
- a table is one block of ``a | b`` rows with its empty cells kept. PDF tables are read
  from the positions of the words (processor/pdf_tables.py).

A PDF is read with permissively licensed libraries: pypdf for the text layer, pdfplumber
for tables, and pdfium (pypdfium2) for pages pypdf cannot decode and to render pages for
OCR. pdfium is not thread-safe. That is fine here: every parse runs in a process of its
own that does one task at a time (processor/isolation.py). Do not call these functions
from two threads of one process.

PyMuPDF (``fitz``) is an OPTIONAL dependency: it is AGPL-licensed and only
installed through the ``pdf-fallback-agpl`` extra. It is imported lazily, for one
thing: harvesting the images inside a PDF. Without it that is skipped, with one
warning per process; text, tables and OCR of scanned PDFs do not need it.

Embedded images: pdf/docx/xlsx parsing ALWAYS harvests the raster images inside
the document — not only in the zero-text OCR fallback. The bytes go to the
shared content-addressed MediaStore and a readable marker

    [image: page3-image1.png — first ~200 characters of OCR text]

is inserted at the position where the image sits, so the embedding model embeds
the OCR content in place. Parsing runs in separate parse processes, which is
why the workers write the bytes themselves (idempotent, safe cross-process) and
only RETURN the row-shaped metadata; the orchestrator writes media/media_refs in
the main process, where the single DB connection lives.

The same reasoning applies to OCR text: a worker cannot read ``media.ocr_text``,
so the OCR result is cached in the store next to the bytes and keyed on the OCR
settings that produced it. A re-parse of unchanged bytes therefore costs zero
Tesseract calls. Harvest and drop counts travel back the same way, in a
MediaCounters the caller passes in.

Selection is two-phase: every image that passes the harvest filters becomes a
CANDIDATE, and only then does the cap pick the most useful ones — OCR-bearing
first, then by area, spread over the pages. First-come-first-served threw away
every image after the first N, which in a 200-page manual means everything past
the title page and the table of contents. Candidates that lose the cap still
reach the store (the digest is the store's own to compute, and their OCR text is
cached for the next run); a separate prune pass removes the ones no document
ends up referencing.
"""

import atexit
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from polder_agent_filesystem.config import (
    MediaConfig,
    OcrConfig,
    ParserExtensionConfig,
    ParsersConfig,
    RedactionConfig,
)
from polder_agent_filesystem.processor import legacy_office, pdf_tables
from polder_agent_filesystem.processor.ocr import (
    deadline_passed,
    get_ocr_engine,
    hybrid_image_bytes_to_text,
    ocr_params_fingerprint,
    parse_deadline,
)
from polder_agent_filesystem.processor.redaction import redact_text
from polder_agent_filesystem.storage.models import MediaCounters
from polder_sdk import docx_text, libreoffice
from polder_sdk.imageguard import probe_pixels
from polder_sdk.mediastore import MediaStore, mime_for_extension

logger = logging.getLogger("filesystem.parser")

_RASTER_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif")

# Lazily created per-process LibreOffice user profile — see _libreoffice_profile_uri().
_LO_PROFILE_DIR: str | None = None

# Set once the "PyMuPDF is not installed" warning has been logged in this process.
_FITZ_MISSING_LOGGED = False

# Set once the "method is libreoffice but soffice was not found" warning has been logged.
_LO_MISSING_LOGGED = False

# The import filter LibreOffice must use for a legacy file, so it never guesses the type from
# the content (an HTML file named .doc would otherwise load as a web page, with its links).
_LO_INFILTERS = {"doc": "MS Word 97", "xls": "MS Excel 97"}
# The compound-file streams a file must hold before LibreOffice sees it.
_LO_REQUIRED_STREAMS = {"doc": ("WordDocument",), "xls": ("Workbook", "Book")}

# --- Embedded image harvesting (markers + filters) ---------------------------

# Leading bytes -> extension. The declared extension (zip member suffix, or
# PyMuPDF's reported ext) is only a hint: an OOXML package happily carries a
# JPEG named .png, and indexing it under the wrong content type would make the
# media endpoint serve an image no browser renders.
_IMAGE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)

# First N characters of OCR text carried inside the marker.
MARKER_EXCERPT_CHARS = 200

# --- Page-render fallback ----------------------------------------------------

# Longest side of a rendered page, in pixels. An A0 floor plan at 300 dpi is
# ~140 megapixels; decoding that inside a parse worker (times
# parsers.max_concurrent_parse) is a host memory event, not a harvest.
PAGE_RENDER_MAX_PIXELS = 4000

# Render resolution when OCR is disabled and there is no parsers.ocr.dpi to
# follow. Matching parsers.ocr.dpi's default keeps the two renders byte-identical.
PAGE_RENDER_DEFAULT_DPI = 300

# Minimum share of non-white pixels for a rendered page to count as content.
# An EMPTY A4 renders to a ~16 KB PNG — comfortably above media.min_bytes — so
# the byte filter alone would index every blank page in the corpus as a scan and
# hang a white thumbnail under an answer. Measured on A4 at 300 dpi: a blank
# page 0.0, a bare page number 0.00006, one line of text 0.0006, a five-line
# paragraph 0.008, a full page of body text 0.13. The threshold sits between
# "page number" and "one line", which is where a page stops being empty.
PAGE_RENDER_MIN_INK = 0.0005

# Share of a page that its pictures must cover for the page to count as a scan. A scanner fills the
# page, but a receipt or a small book on an A4 page fills about half of it; the logo, photo or
# signature on a page without text stays well below.
SCAN_MIN_COVERAGE = 0.5

# Cap on the page numbers spelled out in the fallback log line; the count in
# front of them is the number that matters.
_MAX_LOGGED_PAGES = 20

# --- PDF bookmarks -----------------------------------------------------------

# A document with more bookmarks than this is a generated index, not a set of headings.
_MAX_BOOKMARKS = 5000
# A longer bookmark is a paragraph somebody marked, not a heading.
_MAX_BOOKMARK_CHARS = 300
_MAX_HEADING_LEVEL = 6

# --- HTML tables -------------------------------------------------------------

# Ceiling on the cells one table row is written with (a colspan can claim any number).
_MAX_HTML_COLUMNS = 200
# The most rows a cell can span in a browser.
_MAX_HTML_ROWSPAN = 65_534
# Characters that spanning cells may repeat in one file, or as many as the file itself has: a
# few hundred KB of rows under one wide cell would otherwise become gigabytes of text.
_MAX_HTML_REPEATS = 1_000_000

# --- OOXML zip-bomb guard ----------------------------------------------------

# A .docx/.xlsx is a zip, and python-docx and openpyxl inflate its members with
# no limit of their own: a few hundred KB of deflate can declare gigabytes.
# Python's zipfile never yields more than a member's declared file_size (it cuts
# the stream there), so the sizes in the central directory are a hard ceiling on
# what any reader of the file can be made to inflate. A package whose members
# add up to more than this multiple of the size cap is refused as oversized.
OOXML_MAX_EXPANSION = 20

# The size cap the multiple applies to when the extension sets no max_bytes_mb
# and the caller passes no sources.max_file_size_mb. Mirrors that setting's default.
OOXML_FALLBACK_CAP_MB = 100

# Ceiling on the whole package, in MB, whatever max_bytes_mb says: the multiple
# above grows with the cap, this does not.
OOXML_MAX_TOTAL_MB = 512

# Non-media parts (XML, .rels, and anything outside a media/ or embeddings/
# folder) are what python-docx and openpyxl parse into lxml trees, which cost
# many times their byte size; images are only held as bytes. So they get their
# own, much smaller caps: per part, and summed.
OOXML_MAX_PART_MB = 64
OOXML_MAX_PARTS_TOTAL_MB = 128

# A real document has tens to a few hundred parts; a zip with more members than
# this is built to exhaust the parser, not to be read.
OOXML_MAX_MEMBERS = 10_000

# Folders of an OOXML package that hold binary payloads (images, embedded
# objects) rather than parsed markup: word/media, xl/media, ppt/embeddings, ...
_OOXML_MEDIA_DIRS = frozenset({"media", "embeddings"})

# Worksheets of an .xlsx: _read_xlsx_text opens every workbook with
# read_only=True, where openpyxl streams them (iterparse) instead of building a
# tree, and max_rows_per_sheet stops the read. So they are exempt from the two
# XML caps above, and only from those: they still count toward the whole-package
# ceiling, and sharedStrings.xml, styles.xml and the rest (loaded whole) are not.
_XLSX_STREAMED_PART = re.compile(r"xl/worksheets/sheet[^/]*\.xml")


def _import_fitz() -> Any:
    """Import PyMuPDF lazily; None when the optional AGPL extra is not installed.

    Logs one warning per process (parse workers are separate processes, so each
    worker reports once) naming what is switched off, instead of letting every
    PDF fail with an ImportError.
    """
    global _FITZ_MISSING_LOGGED
    try:
        import fitz  # PyMuPDF (AGPL, optional extra "pdf-fallback-agpl")
    except ImportError:
        if not _FITZ_MISSING_LOGGED:
            _FITZ_MISSING_LOGGED = True
            logger.warning(
                "PyMuPDF is not installed: the images inside PDFs are not harvested "
                "(their text, tables and OCR of scanned PDFs do not need it). Install "
                "the optional extra 'pdf-fallback-agpl' (AGPL-3.0) to enable it."
            )
        return None
    return fitz


#: Message of a :class:`ScannedContentError`. Stored as the file's error; the pipeline compares it
#: to find the files to read again once OCR is available, so a change here needs one there.
SCANNED_MESSAGE = (
    "scanned document: the pages hold images but no text, and OCR is not available in this "
    "version of Polder"
)
#: Message of an :class:`EmptyContentError` for a file without text; compared like the one above.
EMPTY_MESSAGE = "no extractable text (empty or scanned document)"


class ParseError(RuntimeError):
    """Raised when a file cannot be parsed into text."""


class EmptyContentError(ParseError):
    """Raised when parsing succeeded but yielded no text (e.g. a scanned PDF).

    Distinct from ParseError so callers can log this expected outcome at a
    lower level than a genuine parse failure (corrupt file, unsupported
    encoding, LibreOffice crash, ...).
    """


class ScannedContentError(EmptyContentError):
    """Raised when a document gave no text because it looks like a scan and OCR is not available.

    A subclass of EmptyContentError, so a caller that does not tell the two apart keeps working.
    The message (SCANNED_MESSAGE, #355) says so and never quotes the document.
    """


class UnsupportedFormatError(ParseError):
    """Raised for a file in a format Polder does not read: not damaged, not too large.

    ``reason`` is a short machine-readable code (``encrypted``, ``word-6/95``,
    ``biff-too-old``, ``rtf``, ``html``) so a caller can count and summarize these files
    instead of treating each as a parse failure. The message is plain English, names the
    format and never quotes the document.
    """

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason

    def __reduce__(self) -> tuple[Any, ...]:
        # Survives a trip through a process pool with the reason intact.
        return (type(self), (str(self), self.reason))


_UNSUPPORTED_DESCRIPTIONS = {
    "encrypted": "password-protected (encrypted) file",
    "word-6/95": "Word 6.0/95 or older document (Word 97 and newer is supported)",
    "biff-too-old": "Excel 4.0 or older workbook (Excel 5.0 and newer is supported)",
    "rtf": "RTF document saved with a .doc extension",
    "html": "HTML document saved with a .doc or .xls extension",
}


def _unsupported(reason: str) -> UnsupportedFormatError:
    description = _UNSUPPORTED_DESCRIPTIONS.get(reason, reason)
    return UnsupportedFormatError(f"unsupported format: {description}", reason)


class OversizedError(ParseError):
    """Raised when a file exceeds this extension's own max_bytes_mb.

    Distinct from ParseError: nothing failed and nothing is wrong with the
    file — we chose not to read it. The orchestrator gives it status
    'oversized' so 'what did we skip for size?' stays a query rather than a
    log grep, and raising the cap later is an informed decision.
    """


def _sniff_pdf(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(5) == b"%PDF-"


def _read_text(path: Path, max_bytes: int) -> str:
    """Read a text file, tolerating the encodings a file share actually holds.

    UTF-8 with BOM first (Windows tooling loves it), then cp1252 (legacy Windows
    Office/editor output), then UTF-8 with replacement so a single bad byte
    never costs the whole document.
    """
    raw = path.read_bytes()[:max_bytes] if max_bytes else path.read_bytes()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _check_byte_cap(path: Path, cfg: ParserExtensionConfig) -> None:
    """Reject a file above this extension's own cap.

    sources.max_file_size_mb already gates the scan; this is the per-extension
    cap for formats whose in-memory representation dwarfs the file (an XML DOM
    runs ~10x the byte size, times max_concurrent_parse workers — a host memory
    event rather than one failed file).
    """
    if not cfg.max_bytes_mb:
        return
    size = path.stat().st_size
    cap = cfg.max_bytes_mb * 1024 * 1024
    if size > cap:
        raise OversizedError(
            f"oversized: {size / 1024 / 1024:.1f} MB > max_bytes_mb={cfg.max_bytes_mb}"
        )


def _sniff_json(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(512).lstrip(b"\xef\xbb\xbf").lstrip()
    return head[:1] in (b"{", b"[")


def _sniff_xml(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(512).lstrip(b"\xef\xbb\xbf").lstrip()
    return head[:1] == b"<"


def _is_credential_store(root_tag: str, attrib: dict) -> bool:
    """True for a remote-connection-manager export (stored RDP/SSH credentials).

    Recognises the XML shape such exports share: a ``Connections`` root carrying
    encryption attributes. Second belt next to the sources.roots[].exclude
    entry: this predicate is based on the documented schema rather than on every
    real-world export, so it can miss a variant. The directory exclude is the
    guarantee that does not depend on it.
    """
    if _local(root_tag) != "Connections":
        return False
    return any(
        k.split("}")[-1] in ("ConfVersion", "EncryptionEngine", "BlockCipherMode", "Protected")
        for k in attrib
    )


def _local(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _sniff_ooxml(path: Path, marker: str) -> bool:
    """OOXML files are zips containing a characteristic member."""
    if not zipfile.is_zipfile(path):
        return False
    try:
        with zipfile.ZipFile(path) as zf:
            return any(n.startswith(marker) for n in zf.namelist())
    except (zipfile.BadZipFile, OSError):
        return False


def _sniff_text(path: Path) -> bool:
    """Text as parse_text reads it: a UTF-16 byte-order mark, or no NUL in the first bytes."""
    with open(path, "rb") as f:
        head = f.read(_TEXT_SNIFF_BYTES)
    return head[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" not in head


def sniff_matches_extension(path: str | Path, extension: str) -> bool:
    """True when the leading bytes of ``path`` fit ``extension``; the parsers' own checks.

    Covers the file types a project can hold (pdf, docx, xlsx, doc, xls, txt, md, html) with
    the same tests the parsers run before parsing, so an upload that passes here is not refused
    later for its type. A .doc must be a compound file with a WordDocument stream and an .xls
    one with a Workbook or Book stream. Any other extension, and an unreadable file, is False.
    """
    ext = extension.lower().lstrip(".")
    p = Path(path)
    try:
        if ext == "pdf":
            return _sniff_pdf(p)
        if ext == "docx":
            return _sniff_ooxml(p, "word/")
        if ext == "xlsx":
            return _sniff_ooxml(p, "xl/")
        if ext == "doc":
            return legacy_office.ole_has_stream(p, ("WordDocument",))
        if ext == "xls":
            return legacy_office.ole_has_stream(p, ("Workbook", "Book"))
        if ext in ("txt", "md", "html"):
            return _sniff_text(p)
    except OSError:
        return False
    return False


def _ooxml_cap_bytes(cfg: ParserExtensionConfig, max_file_size_mb: int | None = None) -> int:
    """The size cap of one OOXML file in bytes: the extension's max_bytes_mb, else
    sources.max_file_size_mb when the caller passes it, else the fallback."""
    return (cfg.max_bytes_mb or max_file_size_mb or OOXML_FALLBACK_CAP_MB) * 1024 * 1024


def _is_ooxml_media(name: str) -> bool:
    """True for a binary payload (word/media/image1.png), not for parsed markup."""
    if name.lower().endswith((".xml", ".rels")):
        return False
    return any(part in _OOXML_MEDIA_DIRS for part in name.split("/")[:-1])


def _refuse_encrypted_package(path: Path) -> None:
    """A password-protected .docx/.xlsx is a compound file around an EncryptedPackage stream."""
    if legacy_office.ole_has_stream(path, ("EncryptedPackage",)):
        raise _unsupported("encrypted")


def _check_ooxml_expansion(
    path: Path,
    cfg: ParserExtensionConfig,
    max_file_size_mb: int | None = None,
    *,
    streams_worksheets: bool = False,
) -> None:
    """Refuse a zip bomb before python-docx or openpyxl inflates it.

    Reads the central directory only (no member is decompressed). Raises
    OversizedError when the package holds more than OOXML_MAX_MEMBERS members;
    when one non-media part declares more than OOXML_MAX_PART_MB, or all of them
    together more than OOXML_MAX_PARTS_TOTAL_MB; or when every member together
    declares more than OOXML_MAX_EXPANSION times the size cap or more than
    OOXML_MAX_TOTAL_MB, whichever is lower.

    ``streams_worksheets`` (parse_xlsx only) exempts xl/worksheets/sheet*.xml
    from the two XML caps; see _XLSX_STREAMED_PART.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, OSError) as e:
        raise ParseError(f"unreadable zip container: {e}") from e
    if len(infos) > OOXML_MAX_MEMBERS:
        raise OversizedError(
            f"oversized: {len(infos)} zip members > OOXML_MAX_MEMBERS={OOXML_MAX_MEMBERS}"
        )
    mb = 1024 * 1024
    markup = 0
    for info in infos:
        if _is_ooxml_media(info.filename):
            continue
        if streams_worksheets and _XLSX_STREAMED_PART.fullmatch(info.filename):
            continue
        if info.file_size > OOXML_MAX_PART_MB * mb:
            raise OversizedError(
                f"oversized: zip part {info.filename} declares {info.file_size / mb:.1f} MB "
                f"uncompressed > {OOXML_MAX_PART_MB} MB per part"
            )
        markup += info.file_size
    if markup > OOXML_MAX_PARTS_TOTAL_MB * mb:
        raise OversizedError(
            f"oversized: non-media parts declare {markup / mb:.1f} MB uncompressed > "
            f"{OOXML_MAX_PARTS_TOTAL_MB} MB in total"
        )
    total = sum(info.file_size for info in infos)
    if total > OOXML_MAX_TOTAL_MB * mb:
        raise OversizedError(
            f"oversized: {total / mb:.1f} MB uncompressed > OOXML_MAX_TOTAL_MB={OOXML_MAX_TOTAL_MB}"
        )
    cap = _ooxml_cap_bytes(cfg, max_file_size_mb)
    if total > cap * OOXML_MAX_EXPANSION:
        raise OversizedError(
            f"oversized: {total / mb:.1f} MB uncompressed > "
            f"{OOXML_MAX_EXPANSION} x the {cap // mb} MB size cap"
        )


@dataclass
class ParsedDocument:
    """One parsed file: its text plus the images harvested out of it."""

    text: str
    media: list[dict] = field(default_factory=list)
    media_stats: MediaCounters = field(default_factory=MediaCounters)


@dataclass
class _HarvestedImage:
    """One embedded image that passed the harvest filters and reached the store."""

    media_id: str
    ext: str
    mime: str
    byte_size: int
    width: int | None
    height: int | None
    ocr_text: str
    file_name: str
    position: int
    marker: str
    member: str = ""  # zip member name (OOXML only); lets the OCR fallback
    # reuse this image's OCR instead of running it twice

    def to_meta(self) -> dict:
        """Row-shaped, picklable metadata for the orchestrator (no marker)."""
        return {
            "media_id": self.media_id,
            "ext": self.ext,
            "mime": self.mime,
            "byte_size": self.byte_size,
            "width": self.width,
            "height": self.height,
            "ocr_text": self.ocr_text,
            "file_name": self.file_name,
            "position": self.position,
        }


@dataclass
class _ImageCandidate:
    """One image that passed the harvest filters, before the cap has spoken.

    Carries no bytes on purpose: the store write happens the moment a candidate
    is accepted, so a document holding hundreds of screenshots costs disk (which
    tools/prune-media.py reclaims) instead of resident memory in every parse
    worker at once.
    """

    media_id: str
    ext: str
    mime: str
    byte_size: int
    width: int
    height: int
    ocr_text: str
    order: int  # position in document order; unique per document
    page: int = 0  # 1-based PDF page; 0 for formats without pages
    member: str = ""  # zip member name (OOXML)
    rendered: bool = False  # a render of the page itself, not an XObject

    @property
    def area(self) -> int:
        return self.width * self.height


def _relevance_key(candidate: _ImageCandidate) -> tuple[int, int, int]:
    """Ranking key for the cap: OCR text first, then area descending, then position.

    The trailing ``order`` is what makes the whole selection deterministic. It
    is unique within a document, so no two candidates ever tie and ``sorted``
    never has to fall back on input order to break one. That matters beyond
    tidiness: a re-parse that produced a different marker sequence for unchanged
    bytes would read as a content change downstream and cost the index its
    vector reuse — every chunk of the document would be re-embedded for nothing.
    """
    return (0 if candidate.ocr_text else 1, -candidate.area, candidate.order)


def _select_images(
    candidates: list[_ImageCandidate], cap: int, counters: MediaCounters, source: Path
) -> list[_ImageCandidate]:
    """Rank all candidates, then cap — returned in DOCUMENT order.

    The old cap took the first ``cap`` images in document order, so a 200-page
    manual kept its title page and lost every screenshot after page four. This
    collects every candidate first and only then decides:

    1. images WITH OCR text outrank images without — a screenshot carrying text
       instructs the reader, a decorative rule does not;
    2. then area, descending;
    3. spread: at most ``ceil(cap / pages_with_images)`` per page, so one
       image-heavy page cannot claim the entire budget. The quota is relaxed in
       a second pass when it would otherwise leave slots unfilled — an unused
       slot helps nobody.

    Formats without pages (OOXML) put every candidate on page 0, which makes the
    quota equal to the cap and the spread rule a no-op.

    The winners are sorted back into document order before the caller names and
    marks them: the reader follows the document, not the ranking.
    """
    if len(candidates) <= cap:
        return sorted(candidates, key=lambda c: c.order)

    logger.info("Media harvest cap reached (%d of %d candidates): %s", cap, len(candidates), source)
    per_page = -(-cap // len({c.page for c in candidates}))  # ceil
    ranked = sorted(candidates, key=_relevance_key)

    selected: list[_ImageCandidate] = []
    taken: dict[int, int] = {}
    for candidate in ranked:
        if len(selected) >= cap:
            break
        if taken.get(candidate.page, 0) >= per_page:
            continue
        selected.append(candidate)
        taken[candidate.page] = taken.get(candidate.page, 0) + 1

    if len(selected) < cap:
        # The images cluster on a few pages and the quota left the cap
        # unfilled; top it up from the same ranking, quota ignored.
        chosen = {c.order for c in selected}
        for candidate in ranked:
            if len(selected) >= cap:
                break
            if candidate.order not in chosen:
                selected.append(candidate)

    counters.drop("max_per_doc", len(candidates) - len(selected))
    return sorted(selected, key=lambda c: c.order)


def _marker_safe(value: str) -> str:
    """Strip characters that would break the image-marker regex."""
    return value.replace("[", "(").replace("]", ")").replace("\n", " ")


def _media_marker(file_name: str, ocr_text: str) -> str:
    """Build the image marker; the ' — excerpt' half is omitted without OCR text.

    The literal 'image' label is the on-disk contract with
    ``rag.index_manager._IMAGE_MARKER_RE``, which parses it back out of every
    chunk. Change the two together or not at all, with a PARSER_VERSIONS bump.
    """
    name = _marker_safe(file_name).strip()
    excerpt = _marker_safe(" ".join(ocr_text.split()))[:MARKER_EXCERPT_CHARS].strip()
    return f"[image: {name} — {excerpt}]" if excerpt else f"[image: {name}]"


def _sniff_image_ext(data: bytes, fallback: str = "") -> str:
    """Extension from the leading bytes, falling back to the declared one."""
    for magic, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    fallback = fallback.lower().lstrip(".")
    return "jpg" if fallback in ("jpeg", "jpe") else fallback


def _accept_image(
    data: bytes, ext_hint: str, cfg: MediaConfig, counters: MediaCounters, source: str = ""
) -> tuple[str, int, int] | None:
    """Apply the harvest filters. Returns (ext, width, height) or None.

    Every rejection is tallied per reason: without that, a filter set one
    notch too strict silently empties the harvest and the only symptom is an
    index that answers without pictures. ``source`` only labels the WARNING
    line; the counters are the channel that reliably survives the
    parse-process boundary.
    """
    if len(data) < cfg.min_bytes:
        counters.drop("min_bytes")
        return None
    if len(data) > cfg.max_bytes:
        counters.drop("max_bytes")
        return None
    allowed = {e.lower().lstrip(".") for e in cfg.allowed_ext}
    # jpg/jpeg name the same format; accepting one means accepting the other.
    if allowed & {"jpg", "jpeg"}:
        allowed |= {"jpg", "jpeg"}
    ext = _sniff_image_ext(data, ext_hint)
    if ext not in allowed:
        counters.drop("allowed_ext")
        return None
    # max_pixels: too expensive to decode, whatever the byte size says.
    # undecodable: not a filter verdict but a decode failure (truncated stream,
    # exotic TIFF variant); its own bucket so it never reads as "too small".
    probe = probe_pixels(data, max_pixels=cfg.max_pixels)
    if not probe.accepted:
        counters.drop(probe.reason)
        logger.warning(
            "Image refused | reason=%s | source=%s | bytes=%d | dims=%s",
            probe.reason,
            source or ext,
            len(data),
            probe.describe(),
        )
        return None
    width, height = probe.width, probe.height
    if width is None or height is None:  # unreachable: an accepted probe has both
        counters.drop("undecodable")
        return None
    if width < cfg.min_dimensions or height < cfg.min_dimensions:
        counters.drop("min_dimensions")
        return None
    return ext, width, height


def _ocr_harvested_image(
    engine,
    store: MediaStore,
    media_id: str,
    data: bytes,
    params: str,
    counters: MediaCounters,
    ocr_cfg: OcrConfig | None = None,
    ext: str = "png",
    max_pixels: int | None = None,
) -> str:
    """OCR one harvested image, reusing the store's cached text.

    The parse workers deliberately have no database connection, so
    ``media.ocr_text`` is out of reach; the sidecar next to the bytes in the
    content-addressed store is. ``get_ocr`` returning None means "not cached,
    or cached under different OCR settings" — only then does Tesseract run,
    which is what keeps the next parser bump from re-OCR-ing the whole corpus.

    ``ocr_cfg`` feeds the optional VLM second pass (hybrid OCR): when enabled
    and the Tesseract text is too short, the vision model's text replaces it.
    A FAILED second pass keeps the Tesseract text but skips the cache write,
    for the same reason a failed OCR run is never cached: the poor result must
    not be pinned under the vlm-enabled fingerprint forever.

    Nothing is cached when the engine is unavailable: writing "" there would
    mark the image permanently text-free, and installing Tesseract afterwards
    would never fix it. Text that OCR read before is still used then, whatever its settings
    were: switching OCR off saves the time, and does not take text away.
    """
    if engine is None:
        return store.get_ocr(media_id, params=None) or ""
    cached = store.get_ocr(media_id, params=params)
    if cached is not None:
        counters.ocr_cache_hits += 1
        return cached
    if deadline_passed():
        return ""
    text, cache_ok = hybrid_image_bytes_to_text(engine, ocr_cfg, data, ext, max_pixels=max_pixels)
    counters.ocred += 1
    if not cache_ok:
        return text
    try:
        store.put_ocr(media_id, text, params=params)
    except OSError as e:
        # A failed cache write costs the cache, never the image.
        logger.debug("Could not cache OCR text for %s: %s", media_id, e)
    return text


def _ocr_engine_or_none(ocr_cfg: OcrConfig | None):
    """The process-wide OCR engine, or None when disabled/unavailable.

    A missing Tesseract binary is not an error here: the image is still stored
    and still marked, the marker simply carries the file name alone.
    """
    if ocr_cfg is None:
        return None
    engine = get_ocr_engine(ocr_cfg)
    if engine is None or not engine.available():
        return None
    return engine


def _ocr_params(ocr_cfg: OcrConfig | None, engine) -> str:
    """The OCR cache fingerprint, with the languages ``engine`` really reads."""
    if ocr_cfg is None:
        return ""
    return ocr_params_fingerprint(ocr_cfg, languages=getattr(engine, "languages", None))


def _harvest_zip_images(
    path: Path,
    member_prefix: str,
    extension: str,
    media_cfg: MediaConfig | None,
    ocr_cfg: OcrConfig | None,
    counters: MediaCounters | None = None,
) -> tuple[list[_HarvestedImage], dict[str, str]]:
    """Harvest the embedded images of an OOXML container (word/, xl/ media).

    Returns the images the cap kept, plus the OCR text of EVERY candidate
    keyed on its zip member. The zero-text fallback reuses that map: those
    bytes already went through Tesseract during ranking, and running
    them again would produce the identical string at twice the price.
    """
    cap = media_cfg.cap_for(extension) if media_cfg is not None else 0
    if media_cfg is None or cap <= 0:
        return [], {}
    counters = counters if counters is not None else MediaCounters()
    engine = _ocr_engine_or_none(ocr_cfg)
    ocr_params = _ocr_params(ocr_cfg, engine)
    store = MediaStore(Path(media_cfg.dir))
    candidates: list[_ImageCandidate] = []
    try:
        with zipfile.ZipFile(path) as zf:
            # Sorted member order is the document order this format offers, and
            # it is stable across re-parses — the anchor the ranking falls back
            # on when two images are equally relevant.
            members = [
                n
                for n in sorted(zf.namelist())
                if n.startswith(member_prefix) and not n.endswith("/")
            ]
            for name in members:
                try:
                    # The declared size bounds what read() inflates: check it
                    # before the bytes exist, not after.
                    if zf.getinfo(name).file_size > media_cfg.max_bytes:
                        counters.drop("max_bytes")
                        continue
                    data = zf.read(name)
                    accepted = _accept_image(
                        data,
                        name.rsplit(".", 1)[-1],
                        media_cfg,
                        counters,
                        source=f"{path.name}!{name}",
                    )
                    if accepted is None:
                        continue
                    ext, width, height = accepted
                    record = store.put(data, ext=ext, mime=mime_for_extension(ext))
                    ocr_text = _ocr_harvested_image(
                        engine,
                        store,
                        record.media_id,
                        data,
                        ocr_params,
                        counters,
                        ocr_cfg,
                        ext,
                        media_cfg.max_pixels,
                    )
                except Exception as e:
                    # One unreadable member must not cost the other images.
                    logger.debug("Skipping image %s in %s: %s", name, path, e)
                    continue
                candidates.append(
                    _ImageCandidate(
                        media_id=record.media_id,
                        ext=record.ext,
                        mime=record.mime,
                        byte_size=record.byte_size,
                        width=width,
                        height=height,
                        ocr_text=ocr_text,
                        order=len(candidates),
                        member=name,
                    )
                )
    except Exception as e:
        # Never fail a document over its decoration: log and index the text.
        logger.warning("Image harvest failed for %s: %s", path, e)

    pre_ocr = {c.member: c.ocr_text for c in candidates if c.ocr_text}
    out: list[_HarvestedImage] = []
    for position, c in enumerate(_select_images(candidates, cap, counters, path)):
        file_name = c.member.rsplit("/", 1)[-1]
        out.append(
            _HarvestedImage(
                media_id=c.media_id,
                ext=c.ext,
                mime=c.mime,
                byte_size=c.byte_size,
                width=c.width,
                height=c.height,
                ocr_text=c.ocr_text,
                file_name=file_name,
                position=position,
                marker=_media_marker(file_name, c.ocr_text),
                member=c.member,
            )
        )
        counters.harvested += 1
    return out, pre_ocr


def _open_pdfium(path: Path) -> Any:
    """Open a PDF with pdfium; the caller closes it. One thread only (see the module docstring)."""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    return pdfium.PdfDocument(str(path))


def _render_page_png(pdf: Any, page_no: int, dpi: int) -> bytes:
    """Render a whole page (1-based) of a pdfium document to grayscale PNG bytes.

    The media harvest and :func:`_ocr_pdf` both use it, so their bytes for one page are
    IDENTICAL: one render, one Tesseract call and one cache entry serve both. Pages too
    large for ``dpi`` (A0 floor plans) are scaled to PAGE_RENDER_MAX_PIXELS
    instead — their OCR text then comes from the smaller render, which is the
    trade that keeps a parse worker inside its memory budget.

    Deterministic for a given file, page and dpi, so the digest of the result —
    and with it the media id and the OCR cache key — is stable across runs.
    """
    page = pdf[page_no - 1]
    try:
        longest = max(page.get_size()) or 1.0
        scale = min(dpi / 72.0, PAGE_RENDER_MAX_PIXELS / longest)
        bitmap = page.render(scale=scale, grayscale=True)
        try:
            buffer = io.BytesIO()
            resolution = round(scale * 72.0)
            bitmap.to_pil().save(buffer, format="PNG", dpi=(resolution, resolution))
            return buffer.getvalue()
        finally:
            bitmap.close()
    finally:
        page.close()


def _ink_coverage(data: bytes) -> float:
    """Share of non-white pixels in a rendered page (0.0 when undecodable)."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as im:
            histogram = im.convert("L").histogram()
    except Exception:
        return 0.0
    total = sum(histogram)
    return sum(histogram[:250]) / total if total else 0.0


def _page_render_candidate(
    pdf: Any,
    page_no: int,
    order: int,
    dpi: int,
    media_cfg: MediaConfig,
    store: MediaStore,
    engine,
    ocr_params: str,
    counters: MediaCounters,
    source: Path,
    ocr_cfg: OcrConfig | None = None,
) -> _ImageCandidate | None:
    """Harvest the page itself as an image; None when it does not qualify.

    Subject to the same filters as an embedded image, plus an ink check the
    byte filter cannot stand in for (see PAGE_RENDER_MIN_INK): an empty page
    renders well above ``min_bytes`` and would otherwise be indexed as a scan.
    A page that is blank is not a harvest that failed, so it is not tallied as
    a drop either.
    """
    try:
        data = _render_page_png(pdf, page_no, dpi)
        if _ink_coverage(data) < PAGE_RENDER_MIN_INK:
            logger.debug("Page %d in %s renders blank; not harvested", page_no, source)
            return None
        accepted = _accept_image(
            data, "png", media_cfg, counters, source=f"{source} p{page_no} (render)"
        )
        if accepted is None:
            return None
        ext, width, height = accepted
        record = store.put(data, ext=ext, mime=mime_for_extension(ext))
        ocr_text = _ocr_harvested_image(
            engine,
            store,
            record.media_id,
            data,
            ocr_params,
            counters,
            ocr_cfg,
            ext,
            media_cfg.max_pixels,
        )
    except Exception as e:
        # A page that will not render must not cost the rest of the document.
        logger.debug("Page render fallback failed for page %d in %s: %s", page_no, source, e)
        return None
    return _ImageCandidate(
        media_id=record.media_id,
        ext=record.ext,
        mime=record.mime,
        byte_size=record.byte_size,
        width=width,
        height=height,
        ocr_text=ocr_text,
        order=order,
        page=page_no,
        rendered=True,
    )


def _harvest_pdf_images(
    path: Path,
    cfg: ParserExtensionConfig,
    media_cfg: MediaConfig | None,
    ocr_cfg: OcrConfig | None,
    counters: MediaCounters | None = None,
) -> tuple[dict[int, list[str]], list[_HarvestedImage], dict[int, str]]:
    """Harvest embedded PDF images per page.

    Returns (markers per 1-based page, harvested images, OCR text per page).
    The last one lets the scanned-PDF OCR fallback reuse this pass instead of
    rendering and OCR-ing the very same page image a second time.

    An xref is harvested once per document: a header logo repeated on 200 pages
    is one image, and letting it consume the cap 200 times would push out the
    screenshots that carry the actual content.

    Pages that yield NEITHER text NOR an image fall back to a render of the page
    itself. Those are the CCITT/JBIG2-encoded scans that
    ``page.get_images()`` does not surface: with no text layer and no
    detectable image they would be invisible in the index. A
    repeat of an xref already harvested elsewhere counts as "this page has an
    image": rendering a page whose only content is the header logo adds nothing.
    Rendering stops once ``cap`` pages have been harvested this way; page
    renders of one document share a page size and therefore an area, so beyond
    the cap the ranking could only fall back on document order anyway, and
    rendering plus OCR-ing the rest would cost hours for candidates that cannot
    win.

    Every candidate is collected before the cap decides — see
    :func:`_select_images` — so the harvest walks the whole document instead of
    stopping at the first ``cap`` images.
    """
    cap = media_cfg.cap_for("pdf") if media_cfg is not None else 0
    if media_cfg is None or cap <= 0:
        return {}, [], {}
    fitz = _import_fitz()
    if fitz is None:
        return {}, [], {}

    counters = counters if counters is not None else MediaCounters()
    engine = _ocr_engine_or_none(ocr_cfg)
    ocr_params = _ocr_params(ocr_cfg, engine)
    render_dpi = ocr_cfg.dpi if ocr_cfg is not None else PAGE_RENDER_DEFAULT_DPI
    store = MediaStore(Path(media_cfg.dir))
    candidates: list[_ImageCandidate] = []
    seen_xrefs: set[int] = set()
    rendered_pages: list[int] = []
    pdfium_doc: Any = None  # opened for the first page that has to be rendered
    try:
        with fitz.open(str(path)) as doc:
            for i, page in enumerate(doc):
                if i >= cfg.max_pages:
                    break
                page_no = i + 1
                page_has_image = False
                for info in page.get_images(full=True):
                    xref = int(info[0])
                    if xref in seen_xrefs:
                        page_has_image = True  # harvested on an earlier page
                        continue
                    seen_xrefs.add(xref)
                    try:
                        extracted = doc.extract_image(xref)
                        if not extracted:
                            continue
                        data = extracted.get("image") or b""
                        accepted = _accept_image(
                            data,
                            extracted.get("ext", ""),
                            media_cfg,
                            counters,
                            source=f"{path.name} p{page_no}",
                        )
                        if accepted is None:
                            continue
                        ext, width, height = accepted
                        record = store.put(data, ext=ext, mime=mime_for_extension(ext))
                        ocr_text = _ocr_harvested_image(
                            engine,
                            store,
                            record.media_id,
                            data,
                            ocr_params,
                            counters,
                            ocr_cfg,
                            ext,
                            media_cfg.max_pixels,
                        )
                    except Exception as e:
                        # One undecodable XObject must not cost the whole page.
                        logger.debug("Skipping image xref %d in %s: %s", xref, path, e)
                        continue
                    page_has_image = True
                    candidates.append(
                        _ImageCandidate(
                            media_id=record.media_id,
                            ext=record.ext,
                            mime=record.mime,
                            byte_size=record.byte_size,
                            width=width,
                            height=height,
                            ocr_text=ocr_text,
                            order=len(candidates),
                            page=page_no,
                        )
                    )
                if (
                    media_cfg.page_render_fallback
                    and not page_has_image
                    and len(rendered_pages) < cap
                    and not page.get_text().strip()
                ):
                    if pdfium_doc is None:
                        pdfium_doc = _open_pdfium(path)
                    rendered = _page_render_candidate(
                        pdfium_doc,
                        page_no,
                        len(candidates),
                        render_dpi,
                        media_cfg,
                        store,
                        engine,
                        ocr_params,
                        counters,
                        path,
                        ocr_cfg,
                    )
                    if rendered is not None:
                        candidates.append(rendered)
                        rendered_pages.append(page_no)
    except Exception as e:
        logger.warning("Image harvest failed for %s: %s", path, e)
    finally:
        if pdfium_doc is not None:
            pdfium_doc.close()

    if rendered_pages:
        # The operator needs to see this category shrink: these files were the
        # ones that produced neither text nor an image on the previous run.
        logger.info(
            "Page render fallback harvested %d page(s) without a text "
            "layer or an extractable image in %s: pages %s",
            len(rendered_pages),
            path,
            rendered_pages[:_MAX_LOGGED_PAGES],
        )

    markers: dict[int, list[str]] = {}
    page_ocr: dict[int, list[str]] = {}
    harvested: list[_HarvestedImage] = []
    on_page: dict[int, int] = {}
    for position, c in enumerate(_select_images(candidates, cap, counters, path)):
        # PDFs carry no file names for embedded images; a stable, readable
        # position-based name is what the marker and the thumbnail caption end
        # up showing. Numbering follows the SELECTED images, so it
        # stays contiguous per page.
        index = on_page.get(c.page, 0) + 1
        on_page[c.page] = index
        file_name = (
            f"page{c.page}-scan.{c.ext}" if c.rendered else f"page{c.page}-image{index}.{c.ext}"
        )
        marker = _media_marker(file_name, c.ocr_text)
        harvested.append(
            _HarvestedImage(
                media_id=c.media_id,
                ext=c.ext,
                mime=c.mime,
                byte_size=c.byte_size,
                width=c.width,
                height=c.height,
                ocr_text=c.ocr_text,
                file_name=file_name,
                position=position,
                marker=marker,
            )
        )
        counters.harvested += 1
        markers.setdefault(c.page, []).append(marker)
        if c.ocr_text:
            page_ocr.setdefault(c.page, []).append(c.ocr_text)
    return (markers, harvested, {p: "\n".join(t) for p, t in page_ocr.items()})


def _assemble_pdf_text(blocks: list[tuple[int, str]], markers_by_page: dict[int, list[str]]) -> str:
    """Join per-page text blocks, appending each page's image markers to it.

    A page whose only content is an image has no text block at all; it still
    gets a ``[page N]`` header so the marker keeps its position in the
    document instead of drifting to the end.
    """
    by_page: dict[int, list[str]] = {}
    for page_no, block in blocks:
        by_page.setdefault(page_no, []).append(block)
    for page_no in markers_by_page:
        by_page.setdefault(page_no, [f"[page {page_no}]"])

    out: list[str] = []
    for page_no in sorted(by_page):
        chunk = "\n\n".join(by_page[page_no])
        markers = markers_by_page.get(page_no)
        if markers:
            chunk = chunk + "\n" + "\n".join(markers)
        out.append(chunk)
    return "\n\n".join(out)


def _pdfium_text(page: Any) -> str:
    """The text of a pdfium page; "" when it holds no letter or digit (glyphs without a meaning)."""
    textpage = page.get_textpage()
    try:
        text = str(textpage.get_text_bounded())
    finally:
        textpage.close()
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text if any(c.isalnum() for c in text) else ""


def _parse_pdf_with_pdfium(
    path: Path,
    cfg: ParserExtensionConfig,
) -> tuple[list[tuple[int, str]], bool]:
    """Fallback text extraction via pdfium for pages pypdf can't decode.

    pypdf returns "" for pages using fonts without a proper ToUnicode CMap
    (common in PDFs from legacy/technical print drivers), even though the
    page has real, non-scanned text. pdfium handles a broader range of
    font encodings. A page pdfium cannot load is skipped. Returns (page blocks,
    looks_scanned) where looks_scanned
    is only True when no page yielded text AND a page draws an image
    (i.e. image-only pages, not an encoding gap).
    """
    import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

    try:
        blocks: list[tuple[int, str]] = []
        any_images = False
        pdf = _open_pdfium(path)
        try:
            for i in range(min(len(pdf), cfg.max_pages)):
                try:
                    page = pdf[i]
                    try:
                        text = _pdfium_text(page)
                        if text:
                            blocks.append((i + 1, f"[page {i + 1}]\n{text}"))
                        elif not any_images:
                            images = page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])
                            any_images = next(iter(images), None) is not None
                    finally:
                        page.close()
                except Exception as e:  # one damaged page must not cost the others
                    logger.debug("pdfium cannot read page %d of %s: %s", i + 1, path, e)
        finally:
            pdf.close()
        return blocks, (not blocks and any_images)
    except Exception as e:
        logger.debug("pdfium fallback failed for %s: %s", path, e)
        return [], False


def _picture_coverage(page: Any) -> float:
    """Share of a pdfium page that its pictures cover, at most 1.0.

    A scan can be cut into strips, so the areas are added up. A picture inside a form has its
    position relative to that form.
    """
    import pypdfium2.raw as pdfium_c

    left, bottom, right, top = page.get_cropbox()
    area = (right - left) * (top - bottom)
    covered = 0.0
    if area <= 0:
        return covered
    for picture in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
        x0, y0, x1, y1 = picture.get_bounds()
        form = picture.container
        while form is not None:
            x0, y0, x1, y1 = form.get_matrix().on_rect(x0, y0, x1, y1)
            form = form.container
        width = min(x1, right) - max(x0, left)
        height = min(y1, top) - max(y0, bottom)
        covered += max(width, 0.0) * max(height, 0.0) / area
        if covered >= 1.0:
            return 1.0
    return covered


def _letters(text: str) -> int:
    """How many letters and digits a text has."""
    return sum(map(str.isalnum, text))


def _line_key(line: str) -> str:
    """A line without what differs per page: "Page 3 of 10", the time in a fax header."""
    return re.sub(r"\d+", "0", _title_key(line))


def _stamps(page_texts: dict[int, str]) -> set[str]:
    """The lines (:func:`_line_key`) that stand on more than one page, such as a stamp."""
    pages: Counter[str] = Counter()
    for text in page_texts.values():
        pages.update({_line_key(line) for line in text.split("\n")})
    return {line for line, count in pages.items() if count > 1}


def _own_letters(text: str, stamps: set[str]) -> int:
    """How many letters and digits a page has, apart from the ``stamps``."""
    return sum(_letters(line) for line in text.split("\n") if _line_key(line) not in stamps)


def _missed_pages(
    path: Path, page_texts: dict[int, str], sparse: list[int], min_chars: int, stamps: set[str]
) -> tuple[dict[int, str], list[int]]:
    """The ``sparse`` pages (almost no text according to pypdf) of a PDF, looked at with pdfium.

    Returns the text of the pages that only pdfium can decode, and the numbers of the scanned
    pages.
    """
    decoded: dict[int, str] = {}
    scans: list[int] = []
    try:
        pdf = _open_pdfium(path)
        try:
            for page_no in sparse:
                if deadline_passed():
                    break
                try:
                    page = pdf[page_no - 1]
                    try:
                        text = page_texts.get(page_no, "")
                        if not text and (text := _pdfium_text(page)):
                            decoded[page_no] = text
                        if (
                            _own_letters(text, stamps) < min_chars
                            and _picture_coverage(page) >= SCAN_MIN_COVERAGE
                        ):
                            scans.append(page_no)
                    finally:
                        page.close()
                except Exception as e:  # one damaged page must not cost the others
                    logger.debug("pdfium cannot read page %d of %s: %s", page_no, path, e)
        finally:
            pdf.close()
    except Exception as e:
        logger.debug("pdfium cannot open %s: %s", path, e)
    return decoded, scans


def _ocr_pdf(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig,
    pre_ocr_by_page: dict[int, str] | None = None,
    pages: list[int] | None = None,
) -> list[tuple[int, str]]:
    """Render PDF pages and OCR them (scans and vector-only PDFs alike).

    ``pages`` are the pages to read, by default all; at most ``ocr_cfg.max_pages`` are read.
    Pages whose embedded image was already OCR'd during the media harvest are
    reused from ``pre_ocr_by_page`` — for a scanned PDF that is literally the
    same bitmap, and re-rendering it at 300 dpi would double the OCR bill of
    the slowest step in the pipeline. A page that cannot be rendered or read is
    skipped, and once the parse is out of time the pages read so far are the
    result.
    """
    engine = get_ocr_engine(ocr_cfg)
    if engine is None or not engine.available():
        return []

    pre_ocr = pre_ocr_by_page or {}
    blocks: list[tuple[int, str]] = []
    unread: list[int] = []
    try:
        pdf = _open_pdfium(path)
        try:
            wanted = pages or list(range(1, min(len(pdf), cfg.max_pages) + 1))
            if len(wanted) > ocr_cfg.max_pages:
                logger.info(
                    "OCR page cap reached (%d of %d): %s", ocr_cfg.max_pages, len(wanted), path
                )
            for page_no in wanted[: ocr_cfg.max_pages]:
                text = pre_ocr.get(page_no, "")
                if not text:
                    if deadline_passed():
                        logger.info(
                            "OCR out of time at page %d of %d, keeping the text so far: %s",
                            page_no,
                            len(pdf),
                            path,
                        )
                        break
                    # Hybrid pass; this path is uncached, so cache_ok is moot.
                    try:
                        data = _render_page_png(pdf, page_no, ocr_cfg.dpi)
                        text, _ = hybrid_image_bytes_to_text(engine, ocr_cfg, data)
                    except Exception as e:
                        unread.append(page_no)
                        logger.debug("OCR failed for page %d of %s: %s", page_no, path, e)
                if text:
                    blocks.append((page_no, f"[page {page_no} (OCR)]\n{text}"))
        finally:
            pdf.close()
    except Exception as e:
        logger.warning("OCR failed for %s: %s", path, e)
    if unread:
        logger.warning(
            "OCR skipped %d page(s) of %s that cannot be read: pages %s",
            len(unread),
            path,
            unread[:_MAX_LOGGED_PAGES],
        )
    total = sum(len(b) for _, b in blocks) + max(0, 2 * (len(blocks) - 1))
    return blocks if total >= ocr_cfg.min_chars else []


def _with_scanned_pages(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None,
    page_texts: dict[int, str],
    page_count: int,
    page_ocr: dict[int, str],
    counters: MediaCounters,
) -> list[tuple[int, str]]:
    """The page blocks of a PDF that has text, with the text of its scanned pages.

    A scanned page is one with fewer letters than OCR text needs to count (``ocr.min_chars``; a
    scan can carry a stamped page number) and pictures that fill it. Lines that stand on more than
    one page do not count: a stamp or a fax header can be long. Only those pages are read with OCR,
    under the limits of a PDF that is a scan as a whole. The PDF is opened again only when it has
    a page with so little text. Without OCR the scanned pages are counted (``ocr_missing``), so
    that the file is read again once OCR is available.
    """
    blocks = {n: f"[page {n}]\n{text}" for n, text in page_texts.items()}
    if ocr_cfg is None:
        return sorted(blocks.items())
    few = ocr_cfg.min_chars
    stamps = _stamps(page_texts)
    sparse = [
        n for n in range(1, page_count + 1) if _own_letters(page_texts.get(n, ""), stamps) < few
    ]
    if not sparse:
        return sorted(blocks.items())
    decoded, scans = _missed_pages(path, page_texts, sparse, few, stamps)
    texts = page_texts | decoded
    blocks |= {n: f"[page {n}]\n{text}" for n, text in decoded.items()}
    if scans and _ocr_engine_or_none(ocr_cfg) is None:
        counters.ocr_missing += len(scans)
    elif scans:
        for page_no, block in _ocr_pdf(path, cfg, ocr_cfg, page_ocr, scans):
            marker, _, read = block.partition("\n")
            own = texts.get(page_no, "")
            if own and _title_key(own) not in _title_key(read):
                read = f"{own}\n{read}"
            blocks[page_no] = f"{marker}\n{read}"
    return sorted(blocks.items())


def _ocr_zip_images(
    path: Path,
    member_prefix: str,
    ocr_cfg: OcrConfig,
    pre_ocr_by_member: dict[str, str] | None = None,
    max_pixels: int | None = None,
    max_bytes: int | None = None,
    counters: MediaCounters | None = None,
) -> str:
    """OCR embedded raster images of an OOXML container (word/media, xl/media).

    Images already OCR'd by the media harvest are reused via
    ``pre_ocr_by_member`` (keyed on the zip member name) rather than sent
    through Tesseract twice.

    This is the one OCR path whose bytes never passed ``_accept_image``: they
    come straight out of the zip, so ``max_pixels`` is the only thing standing
    between a 100 MP page scan and a full decode inside a parse worker, and
    ``max_bytes`` (default: media.max_bytes's default) the only thing between a
    zip-bomb member and its inflation.

    Without OCR the pictures are counted in ``counters.ocr_missing``.
    """
    engine = _ocr_engine_or_none(ocr_cfg)
    byte_cap = max_bytes if max_bytes is not None else MediaConfig().max_bytes
    pre_ocr = pre_ocr_by_member or {}
    parts: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = [
                n
                for n in sorted(zf.namelist())
                if n.startswith(member_prefix) and n.lower().endswith(_RASTER_EXTS)
            ]
            if engine is None:
                if counters is not None:
                    counters.ocr_missing += len(names)
                return ""
            for i, name in enumerate(names):
                if i >= ocr_cfg.max_images:
                    logger.info("OCR image cap reached (%d): %s", ocr_cfg.max_images, path)
                    break
                text = pre_ocr.get(name)
                if not text:
                    if deadline_passed():
                        logger.info("OCR out of time, keeping the text so far: %s", path)
                        break
                    if zf.getinfo(name).file_size > byte_cap:
                        logger.debug("OCR skips oversized image %s in %s", name, path)
                        continue
                    # Hybrid pass; this path is uncached, so cache_ok is moot.
                    text, _ = hybrid_image_bytes_to_text(
                        engine,
                        ocr_cfg,
                        zf.read(name),
                        name.rsplit(".", 1)[-1].lower(),
                        max_pixels=max_pixels,
                    )
                if text:
                    parts.append(f"[image {i + 1} (OCR)]\n{text}")
    except (zipfile.BadZipFile, OSError) as e:
        logger.warning("OCR failed for %s: %s", path, e)
        return ""
    text = "\n\n".join(parts)
    return text if len(text) >= ocr_cfg.min_chars else ""


def _pdf_page_has_image(page) -> bool:
    """True when the page lists an image XObject in its resources (no decoding).

    Cheap on purpose: dictionary lookups only. Images drawn inline in the content stream or
    inside a form XObject are not seen, so a False answer means "not known to hold an image".
    """
    try:
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else None
        xobjects = resources.get("/XObject") if resources is not None else None
        xobjects = xobjects.get_object() if xobjects is not None else None
        if not xobjects:
            return False
        return any(xobjects[name].get_object().get("/Subtype") == "/Image" for name in xobjects)
    except Exception as e:  # a damaged resource tree must not fail the parse
        logger.debug("PDF page resources unreadable: %s", e)
        return False


def _pdf_headings(reader: Any, max_pages: int) -> dict[int, list[tuple[int, str]]]:
    """The bookmarks of a PDF as ``(level, title)`` per 1-based page, in reading order."""
    found: dict[int, list[tuple[int, str]]] = {}
    try:
        levels = [iter(reader.outline)]
        for _ in range(_MAX_BOOKMARKS):
            item = next(levels[-1], None)
            while item is None or isinstance(item, list):  # a list holds the level below
                if item is None:
                    levels.pop()
                else:
                    levels.append(iter(item))
                if not levels:
                    return found
                item = next(levels[-1], None)
            title = " ".join(str(item.title or "").split())
            page_index = reader.get_destination_page_number(item)
            if not title or len(title) > _MAX_BOOKMARK_CHARS or page_index is None:
                continue
            if 0 <= page_index < max_pages:
                level = min(len(levels), _MAX_HEADING_LEVEL)
                found.setdefault(page_index + 1, []).append((level, title))
    except Exception as e:  # a damaged outline must not fail the parse
        logger.debug("PDF bookmarks unreadable: %s", type(e).__name__)
    return found


def _title_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _add_headings(
    blocks: list[tuple[int, str]], headings: dict[int, list[tuple[int, str]]]
) -> list[tuple[int, str]]:
    """Mark the bookmark titles in the page blocks as ``#`` heading lines.

    The first line of the page that is the title gets the prefix. A title the page does not have
    as a line of its own is put right after the page marker, so the text below it still has its
    heading.
    """
    by_page = dict(blocks)
    for page_no, titles in headings.items():
        marker, *lines = by_page.get(page_no, f"[page {page_no}]").split("\n")
        keys = [_title_key(line) for line in lines]
        absent: list[str] = []
        for level, title in titles:
            prefix = "#" * level
            key = _title_key(title)
            if key in keys:
                at = keys.index(key)
                lines[at], keys[at] = f"{prefix} {lines[at].strip()}", ""
            else:
                absent.append(f"{prefix} {title}")
        by_page[page_no] = "\n".join([marker, *absent, *lines])
    return sorted(by_page.items())


def parse_pdf(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None = None,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
) -> tuple[str, list[dict]]:
    from pypdf import PdfReader

    if not _sniff_pdf(path):
        raise ParseError("not a PDF (magic bytes mismatch)")

    # Harvest first: its per-page OCR is reused by the scanned-PDF fallback
    # below, and the markers are merged into the page blocks at the end.
    markers_by_page, harvested, page_ocr = _harvest_pdf_images(
        path, cfg, media_cfg, ocr_cfg, counters
    )

    reader = PdfReader(str(path))
    page_texts: dict[int, str] = {}
    unreadable_pages: list[int] = []
    image_only_pages = 0  # pages with no text layer that list an image
    counters = counters if counters is not None else MediaCounters()
    page_count = 0
    for i, page in enumerate(reader.pages):
        if i >= cfg.max_pages:
            logger.info("PDF page cap reached (%d): %s", cfg.max_pages, path)
            break
        page_count = i + 1
        try:
            text = page.extract_text() or ""
        except Exception as e:  # pypdf raises assorted per-page errors
            unreadable_pages.append(i + 1)
            logger.debug("PDF page %d unreadable in %s: %s", i + 1, path, e)
            continue
        text = text.strip()
        if text:
            page_texts[i + 1] = text
        elif _pdf_page_has_image(page):
            image_only_pages += 1

    page_texts = pdf_tables.add_tables(path, page_texts, stop=deadline_passed)
    blocks: list[tuple[int, str]] = []
    if not page_texts:
        fallback_blocks, looks_scanned = _parse_pdf_with_pdfium(path, cfg)
        if fallback_blocks:
            logger.info("Recovered text via pdfium fallback (pypdf found none): %s", path)
            page_texts = {n: block.partition("\n")[2] for n, block in fallback_blocks}
        else:
            if not looks_scanned:
                logger.info(
                    "No text layer found and no images detected (scan or vector-only PDF): %s", path
                )
            if ocr_cfg is not None:
                # No text layer at all — scanned or vector-only PDF. Render
                # the pages and OCR them; this covers both cases.
                blocks = _ocr_pdf(path, cfg, ocr_cfg, page_ocr)
                if blocks:
                    logger.info("Recovered text via OCR: %s", path)
            if (
                not blocks
                and not markers_by_page
                and (looks_scanned or image_only_pages)
                and _ocr_engine_or_none(ocr_cfg) is None
            ):
                # Pages with pictures and no text, and nothing to read the pictures: a scan.
                # Reported as such instead of as an empty file (#355).
                raise ScannedContentError(SCANNED_MESSAGE)
    if page_texts:
        blocks = _with_scanned_pages(path, cfg, ocr_cfg, page_texts, page_count, page_ocr, counters)
    if unreadable_pages:
        # One summary line per file instead of one per bad page — malformed
        # filters (e.g. corrupt Ascii85 streams) can affect dozens of pages
        # in a single low-quality PDF. Only a WARNING when nothing was
        # recovered: whole families of generated PDFs trip pypdf per page
        # yet read fine via the fallback chain.
        if blocks:
            logger.info(
                "PDF had %d unreadable page(s), text recovered via fallback in %s: pages %s",
                len(unreadable_pages),
                path,
                unreadable_pages,
            )
        else:
            logger.warning(
                "PDF has %d unreadable page(s) in %s: pages %s",
                len(unreadable_pages),
                path,
                unreadable_pages,
            )
    if blocks:
        blocks = _add_headings(blocks, _pdf_headings(reader, cfg.max_pages))
    return (_assemble_pdf_text(blocks, markers_by_page), [h.to_meta() for h in harvested])


def _append_media_markers(text: str, harvested: list[_HarvestedImage]) -> str:
    """Append one trailing block per harvested image.

    OOXML gives no reliable way to place an image between two paragraphs of the
    extracted text without rebuilding the whole document body from the XML, so
    the markers trail the text — one block each, so every image gets its own
    chunk and its OCR excerpt is retrievable on its own terms.
    """
    if not harvested:
        return text
    block = "\n\n".join(h.marker for h in harvested)
    return f"{text}\n\n{block}" if text else block


def parse_docx(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None = None,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    max_file_size_mb: int | None = None,
) -> tuple[str, list[dict]]:
    import docx

    if not _sniff_ooxml(path, "word/"):
        _refuse_encrypted_package(path)
        raise ParseError("not a DOCX (missing word/ zip member)")
    _check_ooxml_expansion(path, cfg, max_file_size_mb)
    harvested, pre_ocr = _harvest_zip_images(
        path, "word/media/", "docx", media_cfg, ocr_cfg, counters
    )
    document = docx.Document(str(path))
    # Headers, body, footers, notes, and comments, in reading order (#354, #463).
    text = "\n\n".join(docx_text.document_blocks(document, headings=True))
    if ocr_cfg is not None and (not text or not docx_text.has_body_text(document)):
        # Nothing of its own in the body: a scan or screenshots, perhaps under a letterhead
        # (#511). All other content lives in word/media images.
        ocr_text = _ocr_zip_images(
            path,
            "word/media/",
            ocr_cfg,
            pre_ocr,
            max_pixels=media_cfg.max_pixels if media_cfg else None,
            max_bytes=media_cfg.max_bytes if media_cfg else None,
            counters=counters,
        )
        if ocr_text:
            text = f"{text}\n\n{ocr_text}" if text else ocr_text
            logger.info("Recovered text via OCR of embedded images: %s", path)
    return _append_media_markers(text, harvested), [h.to_meta() for h in harvested]


def _sheet_lines(rows: list[dict[int, str]]) -> list[str]:
    """The filled rows of a sheet (text by column) as ``a | b`` lines.

    A row has a cell for every column the sheet uses, so a value stays in its column when a
    neighbor is empty. In a sheet that is mostly empty (legacy_office.MIN_GRID_FILL) only the filled
    cells are written.
    """
    columns = sorted({column for row in rows for column in row})
    if sum(len(row) for row in rows) < legacy_office.MIN_GRID_FILL * len(rows) * len(columns):
        return [" | ".join(row[column] for column in sorted(row)) for row in rows]
    return [" | ".join(row.get(column, "") for column in columns) for row in rows]


def _read_xlsx_text(path: Path, cfg: ParserExtensionConfig, data_only: bool) -> str:
    from openpyxl import load_workbook

    parts: list[str] = []
    # A file object, not a path: openpyxl refuses a path by its extension, and an .xlsx
    # saved as .xls (parse_xls routes it here) would be rejected as "the old .xls format".
    with open(path, "rb") as source:
        wb = load_workbook(source, read_only=True, data_only=data_only)
        try:
            for ws in wb.worksheets:
                rows: list[dict[int, str]] = []
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx >= cfg.max_rows_per_sheet:
                        logger.info(
                            "Sheet row cap reached (%d) in %s [%s]",
                            cfg.max_rows_per_sheet,
                            path,
                            ws.title,
                        )
                        break
                    cells = {
                        column: text
                        for column, value in enumerate(row)
                        if value is not None and (text := str(value).strip())
                    }
                    if cells:
                        rows.append(cells)
                if rows:
                    parts.append(f"[sheet: {ws.title}]\n" + "\n".join(_sheet_lines(rows)))
        finally:
            wb.close()
    return "\n\n".join(parts)


def _read_xlsx_drawings_text(path: Path, max_member_bytes: int = 0) -> str:
    """Extract text from Excel drawing shapes (text boxes).

    openpyxl only reads cell values; documents built entirely out of text
    boxes (common for mapping/diagram sheets) come back empty. Drawing text
    lives in xl/drawings/drawing*.xml as DrawingML <a:t> runs. A drawing whose
    declared size exceeds ``max_member_bytes`` (0 = no cap) is skipped unread.
    """
    import xml.etree.ElementTree as ET

    ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    parts: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            for name in sorted(zf.namelist()):
                if not (name.startswith("xl/drawings/") and name.endswith(".xml")):
                    continue
                if max_member_bytes and zf.getinfo(name).file_size > max_member_bytes:
                    logger.debug("Skipping oversized drawing %s in %s", name, path)
                    continue
                try:
                    root = ET.fromstring(zf.read(name))
                except ET.ParseError:
                    continue
                runs = [el.text for el in root.iter(f"{ns}t") if el.text and el.text.strip()]
                if runs:
                    parts.append(" ".join(runs))
    except (zipfile.BadZipFile, OSError):
        return ""
    return "\n".join(parts)


def parse_xlsx(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None = None,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    max_file_size_mb: int | None = None,
) -> tuple[str, list[dict]]:
    if not _sniff_ooxml(path, "xl/"):
        _refuse_encrypted_package(path)
        raise ParseError("not a XLSX (missing xl/ zip member)")
    _check_ooxml_expansion(path, cfg, max_file_size_mb, streams_worksheets=True)

    harvested, pre_ocr = _harvest_zip_images(
        path, "xl/media/", "xlsx", media_cfg, ocr_cfg, counters
    )
    text = _read_xlsx_text(path, cfg, data_only=True)
    if not text:
        # data_only=True reads cached formula results. A workbook whose
        # formulas were never recalculated/saved by Excel (e.g. generated
        # programmatically) has no cached values and every formula cell
        # reads back as None, even when the sheet has real content. Retry
        # reading the raw formulas/literals as a fallback.
        text = _read_xlsx_text(path, cfg, data_only=False)
        if text:
            logger.info(
                "Recovered text via data_only=False fallback (no cached formula values): %s", path
            )
    if not text:
        # Workbooks whose content is entirely in text-box shapes have no
        # cell values at all; pull the DrawingML text runs instead.
        text = _read_xlsx_drawings_text(path, OOXML_MAX_PART_MB * 1024 * 1024)
        if text:
            logger.info("Recovered text via drawings/text-box fallback: %s", path)
    if not text and ocr_cfg is not None:
        # Screenshot-only workbooks: all content lives in xl/media images.
        text = _ocr_zip_images(
            path,
            "xl/media/",
            ocr_cfg,
            pre_ocr,
            max_pixels=media_cfg.max_pixels if media_cfg else None,
            max_bytes=media_cfg.max_bytes if media_cfg else None,
            counters=counters,
        )
        if text:
            logger.info("Recovered text via OCR of embedded images: %s", path)
    return _append_media_markers(text, harvested), [h.to_meta() for h in harvested]


def _libreoffice_profile_uri() -> str:
    """Return a file:// URI for this process's private LibreOffice profile.

    LibreOffice serializes on its user profile directory: a second soffice
    process started while another holds the default profile exits 1 and
    writes NOTHING to stderr. Parse workers are separate processes
    (processor/isolation.py, parsers.max_concurrent_parse), so every worker
    needs its own profile or roughly half the conversions fail at random.

    The profile is created once per process and reused for that process's
    whole lifetime: building a fresh one costs ~2.4s per conversion versus
    ~0.9s when reused. Conversions within a worker are sequential, so a
    single profile per process is collision-free.

    Before every conversion the profile gets the hardening settings of
    :func:`polder_sdk.libreoffice.write_profile_settings` (macros off, links
    never updated, formulas never recalculated on load; ADR 0021). A profile
    that cannot be hardened is not used: the error is a ParseError, so the
    built-in reader takes over.
    """
    global _LO_PROFILE_DIR
    if _LO_PROFILE_DIR is None:
        directory = tempfile.mkdtemp(prefix=f"fsagent-lo-profile-{os.getpid()}-")
        # Best-effort: pool workers exiting cleanly run atexit; a killed
        # worker leaves the dir for the OS temp sweeper.
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        _LO_PROFILE_DIR = directory
    try:
        libreoffice.write_profile_settings(Path(_LO_PROFILE_DIR))
    except OSError as e:
        raise ParseError(f"LibreOffice profile could not be hardened: {e}") from e
    return "file:///" + _LO_PROFILE_DIR.replace("\\", "/")


def parse_json(
    path: Path, cfg: ParserExtensionConfig, redaction: RedactionConfig | None = None
) -> str:
    """JSON -> structure-aware flattened text (node-red / openapi / generic)."""
    from polder_agent_filesystem.processor import structured

    _check_byte_cap(path, cfg)
    if not _sniff_json(path):
        raise ParseError("not JSON (magic bytes mismatch)")

    text = _read_text(path, cfg.max_bytes_mb * 1024 * 1024)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        # JSONL / NDJSON: one object per line. Common for exports and logs.
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows = []
                break
        if not rows:
            raise ParseError(f"invalid JSON: {e}") from e
        logger.info("Recovered text via JSONL fallback: %s", path)
        data = rows

    shape = structured.detect_shape(data)
    logger.info("Detected shape=%s for %s", shape, path)
    return structured.emit(data, cfg, title=path.stem, redaction=redaction)


def parse_xml(
    path: Path, cfg: ParserExtensionConfig, redaction: RedactionConfig | None = None
) -> str:
    """XML/XSL/XSLT -> structure-aware flattened text.

    Uses defusedxml: stdlib ElementTree does not expand external entities, but
    it IS vulnerable to entity-expansion blowups (billion laughs), and a
    MemoryError in a parse worker takes the process down rather than the file.
    """
    from defusedxml.common import DefusedXmlException
    from defusedxml.ElementTree import fromstring

    from polder_agent_filesystem.processor import structured

    _check_byte_cap(path, cfg)
    if not _sniff_xml(path):
        raise ParseError("not XML (magic bytes mismatch)")

    # Bytes, not str: ElementTree raises ValueError on a str carrying an
    # encoding declaration, which most of these files have.
    raw = path.read_bytes()
    try:
        root = fromstring(raw)
    except DefusedXmlException as e:
        raise ParseError(f"unsafe XML rejected: {type(e).__name__}") from e
    except Exception as e:
        raise ParseError(f"invalid XML: {type(e).__name__}: {e}") from e

    if _is_credential_store(root.tag, root.attrib):
        # Deliberate refusal, not a failure: report it as empty so it never
        # hides among genuine parse errors. The directory exclude in
        # config.yaml is the primary guard; this is defence in depth.
        logger.warning("Refusing credential-store XML (remote connection manager export): %s", path)
        return ""

    data = structured.element_to_node(root, cfg)
    if isinstance(data, dict):
        data = {_local(root.tag): data}
    return structured.emit(data, cfg, title=path.stem, redaction=redaction)


_HTML_HEADINGS = ("h1", "h2", "h3", "h4")
_HTML_TEXT_TAGS = (*_HTML_HEADINGS, "p", "li", "td", "th", "pre", "caption", "dt", "dd")


def _html_text(element: Any) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


def _words(strings: list[str]) -> str:
    return " ".join(" ".join(strings).split())


class _HtmlTables:
    """The rows and cells of an HTML document, and the text that belongs to each.

    Read in one pass over the document. A row or cell without its end tag lies around everything
    after it, so asking each one for its own content would take quadratic time, and its whole
    content would repeat the text of the others.
    """

    def __init__(self, soup: Any) -> None:
        from bs4.element import CData, NavigableString, Tag

        #: Rows and cells (by id) that hold headings or another table: page layout, not data.
        self._layout: set[int] = set()
        self._cells: dict[int, list[Any]] = {}
        self._row: dict[int, Any] = {}
        self._table: dict[int, Any] = {}
        self._group: dict[int, Any] = {}
        # Text by the nearest row or cell around it, and by the nearest element that is read.
        self._text: dict[int, list[str]] = {}
        self._loose: dict[int, list[str]] = {}

        # Per element: the nearest table, row group, row, row or cell, and element that is read, and
        # the rows and cells around it as a linked list.
        around: dict[int, tuple[Any, Any, Any, Any, Any, Any]] = {id(soup): (None,) * 6}
        for node in soup.descendants:
            table, group, row, holder, read, outer = around[id(node.parent)]
            if not isinstance(node, Tag):
                # The exact types: a comment is a subclass.
                if type(node) in (NavigableString, CData):
                    self._text.setdefault(id(holder), []).append(str(node))
                    self._loose.setdefault(id(read), []).append(str(node))
                continue
            if node.name == "table" or node.name in _HTML_HEADINGS:
                above = outer
                while above is not None and id(above[0]) not in self._layout:
                    self._layout.add(id(above[0]))
                    above = above[1]
            if node.name == "table":
                table = group = node
            elif node.name in ("thead", "tbody", "tfoot"):
                group = node
            elif node.name == "tr":
                row = holder = node
                self._table[id(node)] = table
                self._group[id(node)] = group
            elif node.name in ("td", "th"):
                holder = node
                self._cells.setdefault(id(row), []).append(node)
            if holder is node:
                outer = (node, outer)
            if node.name == "tr" or node.name in _HTML_TEXT_TAGS:
                read = node
            self._row[id(node)] = row
            around[id(node)] = (table, group, row, holder, read, outer)

    def is_layout(self, element: Any) -> bool:
        return id(element) in self._layout

    def in_data_row(self, element: Any) -> bool:
        """Whether the element's text is written with the row it stands in."""
        row = self._row[id(element)]
        return row is not None and not self.is_layout(row)

    def table(self, row: Any) -> Any:
        return self._table[id(row)]

    def group(self, row: Any) -> Any:
        """The ``<thead>``, ``<tbody>`` or ``<tfoot>`` of a row, else its table."""
        return self._group[id(row)]

    def cells(self, row: Any) -> list[Any]:
        """The cells of a row, also inside a form or a cell that is not closed."""
        return self._cells.get(id(row), [])

    def text(self, holder: Any) -> str:
        """The text of a cell, or the text of a row that is in none of its cells."""
        return _words(self._text.get(id(holder), []))

    def loose_text(self, holder: Any) -> str:
        """The text of a row or cell that is in none of the elements that are read themselves."""
        return _words(self._loose.get(id(holder), []))


def _html_span(cell: Any, name: str, most: int) -> int:
    value = str(cell.get(name, "1")).strip()
    if name == "rowspan" and value == "0":
        return most  # to the end of the row group
    return min(max(int(value), 1), most) if value.isdecimal() and len(value) < 10 else 1


def _html_row(
    cells: list[tuple[str, int, int]], spans: dict[int, tuple[int, str]]
) -> tuple[dict[int, str], int, list[str]]:
    """The texts of one ``<tr>`` by column, from its cells as (text, colspan, rowspan).

    Like in a Word table, a cell that spans columns or rows is repeated in each of them, so the
    values below and next to it stay in their columns. ``spans`` carries the cells that run on
    into the next rows: column -> (rows left, text). Also returns how many characters are such
    repeats, and the texts beyond the last column that is written.
    """
    row: dict[int, str] = {}
    for column, (left, text) in list(spans.items()):
        row[column] = text
        if left > 1:
            spans[column] = (left - 1, text)
        else:
            del spans[column]
    if not cells:  # what spans it is written in the rows that have cells
        return {}, 0, []
    separator = len(" | ")
    repeated = sum(len(text) + separator for text in row.values())
    beyond: list[str] = []
    column = 0
    for text, width, height in cells:
        while column in row:
            column += 1
        if column >= _MAX_HTML_COLUMNS:
            beyond.append(text)
            continue
        end = min(column + width, _MAX_HTML_COLUMNS)
        repeated += (end - column - 1) * (len(text) + separator)
        for n in range(column, end):
            row[n] = text
            if height > 1:
                spans[n] = (height - 1, text)
        column = end
    return row, repeated, beyond


def _pack_lines(lines: list[str], max_chars: int) -> list[str]:
    """``lines`` as newline-joined blocks of about ``max_chars``."""
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for line in lines:
        if size + len(line) > max_chars and buf:
            out.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        out.append("\n".join(buf))
    return out


def parse_html(path: Path, cfg: ParserExtensionConfig) -> str:
    """HTML -> visible text: headings as section markers, tables as rows.

    Every ``[h1]`` to ``[h4]`` starts a new block. A table is a block of its own with one
    ``a | b`` line per ``<tr>``, whatever its size; a table that only lays out the page (it holds
    headings or tables) is read as the text in it. Text in a row but in none of its cells follows
    the table as plain text.
    """
    from bs4 import BeautifulSoup

    _check_byte_cap(path, cfg)
    text = _read_text(path, cfg.max_bytes_mb * 1024 * 1024)
    soup = BeautifulSoup(text, "html.parser")

    # Read the title BEFORE stripping <head> — it lives inside it.
    title_tag = soup.title
    title = (title_tag.string or "").strip() if title_tag is not None else ""
    if title_tag is not None and title:
        title_tag.decompose()  # without a <head> it would count as text of the page

    for tag in soup(["script", "style", "noscript", "head", "meta", "link"]):
        tag.decompose()

    tables = _HtmlTables(soup)
    blocks: list[str] = []
    lines: list[str] = [f"[title] {title}"] if title else []
    table: Any = None  # the <table> whose rows are being collected
    group: Any = None  # the row group of the last row: no cell spans rows of the next one
    table_rows: list[str] = []
    spans: dict[int, tuple[int, str]] = {}
    room = max(_MAX_HTML_REPEATS, len(text))  # for what the spanning cells repeat
    is_flat = False  # out of room: the rest of the table has no columns

    def end_table() -> None:
        nonlocal table, is_flat
        if table_rows:
            blocks.append("\n".join(table_rows))
        table, is_flat = None, False
        table_rows.clear()
        spans.clear()

    def end_text() -> None:
        blocks.extend(_pack_lines(lines, cfg.block_max_chars))
        lines.clear()

    for el in soup.find_all([*_HTML_TEXT_TAGS, "tr"]):
        if el.name == "tr" and not tables.is_layout(el):
            if tables.table(el) is not table:
                end_table()
                end_text()
                table = tables.table(el)
            if tables.group(el) is not group:
                group = tables.group(el)
                spans.clear()
            cells = [
                (
                    tables.text(cell),
                    _html_span(cell, "colspan", _MAX_HTML_COLUMNS),
                    _html_span(cell, "rowspan", _MAX_HTML_ROWSPAN),
                )
                for cell in tables.cells(el)
            ]
            row, repeated, beyond = _html_row(cells, spans)
            is_flat = is_flat or repeated > room
            if is_flat:
                spans.clear()
                if any(t for t, _, _ in cells):
                    table_rows.append(" ".join(t for t, _, _ in cells if t))
            else:
                room -= repeated
                if any(row.values()):
                    table_rows.append(" | ".join(row.get(n, "") for n in range(max(row) + 1)))
                lines.extend(t for t in beyond if t)
            if t := tables.text(el):
                lines.append(t)
            continue
        if el.name != "tr" and tables.in_data_row(el):
            continue  # written with its row
        # The headings, paragraphs and tables of a layout cell follow by themselves.
        t = tables.loose_text(el) if tables.is_layout(el) else _html_text(el)
        if not t:
            continue
        end_table()
        if el.name in _HTML_HEADINGS:
            end_text()
            lines.append(f"[{el.name}] {t}")
        else:
            lines.append(t)
    end_table()
    end_text()

    if not blocks or blocks == [f"[title] {title}"]:
        # No structural tags — fall back to the whole visible body, under the title.
        blocks.append(_html_text(soup))
    return "\n\n".join(b.strip() for b in blocks if b.strip())


#: Bytes inspected for NUL when deciding whether a .txt/.md file is text at all.
_TEXT_SNIFF_BYTES = 8192


def parse_text(path: Path, cfg: ParserExtensionConfig) -> str:
    """Plain text and Markdown -> the text as written (Markdown is not rendered).

    Headings, lists and emphasis markers stay as they are: they read well enough
    for the embedding model and keep a heading next to the paragraphs it covers.
    Encodings follow :func:`_read_text` (UTF-8 with or without BOM, then cp1252),
    plus UTF-16 when a byte-order mark says so. A file with NUL bytes is a
    renamed binary, not text, and is reported rather than indexed as noise.
    """
    _check_byte_cap(path, cfg)
    raw = path.read_bytes()
    if cfg.max_bytes_mb:
        raw = raw[: cfg.max_bytes_mb * 1024 * 1024]
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError as e:
            raise ParseError(f"cannot decode as UTF-16: {e.reason}") from e
    else:
        if b"\x00" in raw[:_TEXT_SNIFF_BYTES]:
            raise ParseError("not a text file (NUL bytes)")
        text = _read_text(path, cfg.max_bytes_mb * 1024 * 1024)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _libreoffice_binary(parsers: ParsersConfig) -> tuple[str | None, str]:
    """The checked real path of ``parsers.libreoffice_path``, or (None, why it cannot be used).

    The path must pass :func:`polder_sdk.libreoffice.check_binary` (an executable regular file
    named soffice, soffice.exe or soffice.bin, not on a network share, not writable by other
    users); a bare ``soffice`` is looked up on ``PATH``, as the setting always allowed. Nothing
    is started. This runs before every conversion, so a program that was swapped after the
    administrator chose it is refused.
    """
    configured = parsers.libreoffice_path
    if not configured:
        return None, "empty"
    try:
        return str(libreoffice.check_binary(configured, allow_bare=True)), ""
    except libreoffice.LibreOfficeError as exc:
        return None, str(exc)


def _libreoffice_available(parsers: ParsersConfig, ext: str) -> bool:
    """True when ``parsers.libreoffice_path`` names a program that passes the checks and this
    computer can run it without network.

    Called only for an extension whose ``method`` is ``"libreoffice"``. When the path is
    empty or refused (not found, not named soffice, writable by others, ...), or the network
    block does not work here (:func:`polder_sdk.libreoffice.confinement_status`: Windows, no
    bwrap, ...), the built-in reader takes over and ONE warning per process says why: a parse
    worker is a separate process, so each worker reports once rather than once per file.
    """
    global _LO_MISSING_LOGGED
    binary, problem = _libreoffice_binary(parsers)
    if binary is not None:
        status = libreoffice.confinement_status()
        if status.enforced:
            return True
        problem = libreoffice.unconfined_message(status)
    if not _LO_MISSING_LOGGED:
        _LO_MISSING_LOGGED = True
        logger.warning(
            "parsers.extensions.%s.method is 'libreoffice' but LibreOffice cannot be used (%s): "
            "using the built-in reader (text and numbers, no images)",
            ext,
            problem,
        )
    return False


def legacy_route(parsers: ParsersConfig, ext: str) -> str:
    """How a ``.doc``/``.xls`` file is read right now: ``"libreoffice"`` or ``"builtin"``.

    ``"libreoffice"`` only when ``parsers.extensions.<ext>.method`` says so AND the program
    passes the checks AND this computer can block its network access, the same conditions
    :func:`_libreoffice_available` applies before a conversion, but silent and without starting
    anything. The pipeline stores it to find out that the setting was switched (issue #356).
    """
    cfg = parsers.extensions.get(ext)
    if cfg is None or cfg.method != "libreoffice":
        return "builtin"
    binary, _problem = _libreoffice_binary(parsers)
    if binary is None or not libreoffice.confinement_status().enforced:
        return "builtin"
    return "libreoffice"


def _legacy_failure(kind: str, error: Exception) -> ParseError:
    """Map a legacy reader's error to the registry's: unsupported stays distinct."""
    if isinstance(error, legacy_office.LegacyUnsupported):
        return _unsupported(error.reason)
    return ParseError(f"corrupt or unreadable {kind} file: {error}")


def _refuse_foreign(path: Path, kind: str) -> None:
    """Refuse a non-compound file that is a known other format; else do nothing."""
    reason = legacy_office.foreign_format(path, kind)
    if reason:
        # Follow-up: read RTF and HTML saved under a .doc/.xls extension instead of refusing it.
        raise _unsupported(reason)


def parse_doc(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None = None,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    max_file_size_mb: int | None = None,
) -> tuple[str, list[dict]]:
    """Word 97-2003 .doc via the built-in reader: main-story text, no images.

    A file named .doc that is really a .docx goes to :func:`parse_docx`. Encrypted
    files, Word 6.0/95 and older, and RTF or HTML saved as .doc raise
    :class:`UnsupportedFormatError`; damaged files raise ParseError.
    """
    _check_byte_cap(path, cfg)
    if _sniff_ooxml(path, "word/"):
        return parse_docx(path, cfg, ocr_cfg, media_cfg, counters, max_file_size_mb)
    found = legacy_office.ole_streams(path, ("WordDocument", "EncryptedPackage"))
    if "EncryptedPackage" in found:
        raise _unsupported("encrypted")
    if "WordDocument" not in found:
        _refuse_foreign(path, "doc")
        raise ParseError("not a Word 97-2003 document (no WordDocument stream)")
    try:
        return legacy_office.read_doc_text(path), []
    except (legacy_office.LegacyUnsupported, legacy_office.LegacyCorrupt) as e:
        raise _legacy_failure(".doc", e) from e


def parse_xls(
    path: Path,
    cfg: ParserExtensionConfig,
    ocr_cfg: OcrConfig | None = None,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    max_file_size_mb: int | None = None,
) -> tuple[str, list[dict]]:
    """Excel 5.0-2003 .xls via the built-in reader: cell text and numbers, no images.

    A file named .xls that is really an .xlsx goes to :func:`parse_xlsx`. Encrypted
    files, Excel 4.0 and older, and HTML saved as .xls raise
    :class:`UnsupportedFormatError`; damaged files raise ParseError. Output follows
    :func:`_read_xlsx_text`.
    """
    _check_byte_cap(path, cfg)
    if _sniff_ooxml(path, "xl/"):
        return parse_xlsx(path, cfg, ocr_cfg, media_cfg, counters, max_file_size_mb)
    found = legacy_office.ole_streams(path, ("Workbook", "Book", "EncryptedPackage"))
    if "EncryptedPackage" in found:
        raise _unsupported("encrypted")
    if not found & {"Workbook", "Book"}:
        _refuse_foreign(path, "xls")
        raise ParseError("not an Excel 5.0-2003 workbook (no Workbook stream)")
    try:
        return legacy_office.read_xls_text(path, cfg.max_rows_per_sheet), []
    except (legacy_office.LegacyUnsupported, legacy_office.LegacyCorrupt) as e:
        raise _legacy_failure(".xls", e) from e


def _copy_capped(source: Path, target: Path, cap_bytes: int | None) -> None:
    """Copy ``source`` to ``target``, refusing more than ``cap_bytes`` (None: no cap).

    The cap applies to what is copied, not to the size seen earlier: a file that grows between
    the check and the copy still cannot fill the temporary folder.
    """
    copied = 0
    with source.open("rb") as reader, target.open("wb") as writer:
        while chunk := reader.read(1024 * 1024):
            copied += len(chunk)
            if cap_bytes is not None and copied > cap_bytes:
                raise OversizedError(
                    f"oversized: more than {cap_bytes / 1024 / 1024:.1f} MB while copying "
                    "for LibreOffice"
                )
            writer.write(chunk)


def _check_legacy_input(copy: Path, kind: str) -> None:
    """Refuse a file LibreOffice must not see: anything but a Word 97 or Excel compound file.

    ``copy`` is the private copy that will be converted, so what is checked is what LibreOffice
    reads. A text format under a legacy name (HTML, RTF, flat XML), an OOXML package, or a
    compound file without the main stream raises ParseError: the built-in reader then reads
    the original, or names why it cannot.
    """
    reason = legacy_office.foreign_format(copy, kind)
    if reason is not None:
        raise ParseError(f"not handed to LibreOffice: {reason} under a .{kind} name")
    if not legacy_office.ole_streams(copy, _LO_REQUIRED_STREAMS[kind]):
        raise ParseError(f"not handed to LibreOffice: not a .{kind} compound file")


def parse_legacy_office(
    path: Path,
    cfg: ParserExtensionConfig,
    parsers: ParsersConfig,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    max_file_size_mb: int | None = None,
) -> tuple[str, list[dict]]:
    """Legacy .doc/.xls via LibreOffice headless pre-conversion (opt-in).

    Used only when the extension's ``method`` is ``"libreoffice"`` (see
    :func:`extract_document`). Converts to the OOXML equivalent in a temp dir, then
    delegates to the native parser. Requires parsers.libreoffice_path in config.

    LibreOffice never reaches the network (ADR 0022): it runs behind
    :func:`polder_sdk.libreoffice.confine`, and without a working block it is not started.
    It sees only a private copy of the file that is a Word 97 or Excel compound file
    (:func:`_check_legacy_input`), named ``document.doc``/``document.xls``, opened with an
    explicit import filter (``--infilter``), so it never guesses another format.

    soffice runs with an allowlisted environment (no PYTHONHOME/PYTHONPATH, no
    proxy variables, no tokens), with macros, link updates and formula
    recalculation off in its profile, and in its own process group that is
    ended on a timeout. Inheriting PYTHONHOME/PYTHONPATH from the agent's venv
    makes LibreOffice's bundled Python resolve against the wrong prefix and
    print "Could not find platform independent libraries <prefix>". Note that
    damaged files can ALSO report "source file could not be loaded", which is
    a different complaint:
    removing the env leak removes one cause, it does not make a broken file
    convert.

    Images are harvested through the converted file. The conversion already
    produces a .docx/.xlsx carrying the embedded images, so routing the media
    config through is all it takes; the bytes reach the store before the temp
    directory disappears.
    """
    binary, problem = _libreoffice_binary(parsers)
    if binary is None:
        raise ParseError(f"LibreOffice cannot be used: {problem}")
    kind = "doc" if path.suffix.lower() == ".doc" else "xls"
    target_ext = "docx" if kind == "doc" else "xlsx"
    _check_byte_cap(path, cfg)
    with tempfile.TemporaryDirectory(prefix="fsagent-lo-") as tmp:
        source_dir = Path(tmp) / "in"
        out_dir = Path(tmp) / "out"
        source_dir.mkdir()
        out_dir.mkdir()
        source = source_dir / f"document.{kind}"
        cap_mb = cfg.max_bytes_mb or max_file_size_mb
        try:
            _copy_capped(path, source, cap_mb * 1024 * 1024 if cap_mb else None)
        except OSError as e:
            raise ParseError(f"the file could not be copied for LibreOffice: {e}") from e
        _check_legacy_input(source, kind)
        cmd = [
            binary,
            f"-env:UserInstallation={_libreoffice_profile_uri()}",
            "--headless",
            *libreoffice.CONVERT_FLAGS,
            f"--infilter={_LO_INFILTERS[kind]}",
            "--convert-to",
            target_ext,
            "--outdir",
            str(out_dir),
            str(source),
        ]
        try:
            cmd = libreoffice.confine(cmd)
        except libreoffice.LibreOfficeError as e:
            raise ParseError(f"LibreOffice cannot be used: {e}") from e
        # An allowlist (PATH, HOME, TEMP, locale, ...): no proxy variables, no
        # tokens, no PYTHONHOME/PYTHONPATH. The process runs in its own group and
        # its whole tree is ended on a timeout.
        try:
            proc = libreoffice.run_tree(
                cmd,
                cwd=tmp,
                env=libreoffice.conversion_env(),
                timeout_s=libreoffice.CONVERT_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ParseError(f"LibreOffice conversion failed: {e}") from e
        if proc.returncode != 0:
            # A profile clash prints nothing at all, so an empty stderr would
            # otherwise yield a bare "LibreOffice exit 1:" with no diagnosis.
            detail = (
                proc.stderr.decode(errors="replace").strip()
                or proc.stdout.decode(errors="replace").strip()
                or "no output on stdout/stderr"
            )
            raise ParseError(f"LibreOffice exit {proc.returncode}: {detail[:300]}")
        converted = out_dir / (source.stem + "." + target_ext)
        if not converted.exists():
            raise ParseError("LibreOffice produced no output file")
        if target_ext == "docx":
            return parse_docx(converted, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb)
        return parse_xlsx(converted, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb)


def extract_document(
    abspath: str,
    extension: str,
    parsers: ParsersConfig,
    media_cfg: MediaConfig | None = None,
    counters: MediaCounters | None = None,
    *,
    max_file_size_mb: int | None = None,
) -> ParsedDocument:
    """Dispatch a file to its configured parser. Raises ParseError on failure.

    ``max_file_size_mb`` is sources.max_file_size_mb: the size cap the OOXML
    zip-bomb guard multiplies when the extension sets no max_bytes_mb.

    With ``media_cfg`` set, pdf/docx/xlsx, and the legacy doc/xls that LibreOffice
    converts into them (``method: "libreoffice"``), also harvest their embedded images
    into the MediaStore and return the row-shaped metadata; the caller (the
    orchestrator, on the main process) writes media/media_refs. The built-in .doc/.xls
    readers harvest no images.

    ``counters`` may be supplied by the caller so the harvest tally survives a
    ParseError: a screenshot-only PDF harvests images and THEN raises
    EmptyContentError, and those images would otherwise never show up in the
    run summary.
    """
    ext = extension.lower().lstrip(".")
    cfg = parsers.extensions.get(ext)
    if cfg is None or not cfg.enabled:
        raise ParseError(f"no enabled parser for extension '{ext}'")

    counters = counters if counters is not None else MediaCounters()
    # Half of the hard limit: a slow scan then keeps what was read, instead of being ended with
    # nothing, and the step that runs when the time is up still has the other half to finish.
    with parse_deadline(parsers.file_timeout_s / 2):
        return _extract(Path(abspath), ext, cfg, parsers, media_cfg, counters, max_file_size_mb)


def _extract(
    path: Path,
    ext: str,
    cfg: ParserExtensionConfig,
    parsers: ParsersConfig,
    media_cfg: MediaConfig | None,
    counters: MediaCounters,
    max_file_size_mb: int | None,
) -> ParsedDocument:
    """:func:`extract_document` for an enabled extension, inside its time budget."""
    media: list[dict] = []
    try:
        if ext == "pdf":
            text, media = parse_pdf(path, cfg, parsers.ocr, media_cfg, counters)
        elif ext == "docx":
            text, media = parse_docx(path, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb)
        elif ext == "xlsx":
            text, media = parse_xlsx(path, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb)
        elif ext in ("doc", "xls"):
            converted: tuple[str, list[dict]] | None = None
            if cfg.method == "libreoffice" and _libreoffice_available(parsers, ext):
                try:
                    converted = parse_legacy_office(
                        path, cfg, parsers, media_cfg, counters, max_file_size_mb
                    )
                except ParseError as e:
                    # A conversion that failed (damaged, encrypted, too slow) is not the end:
                    # the built-in reader may still read the file, or name why it cannot.
                    logger.info(
                        "LibreOffice could not convert a .%s file: using the built-in reader", ext
                    )
                    logger.debug("LibreOffice conversion failed: %s", e)
            if converted is not None:
                text, media = converted
            elif ext == "doc":
                text, media = parse_doc(
                    path, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb
                )
            else:
                text, media = parse_xls(
                    path, cfg, parsers.ocr, media_cfg, counters, max_file_size_mb
                )
        elif ext == "json":
            text = parse_json(path, cfg, parsers.redaction)
        elif ext in ("xml", "xsl", "xslt"):
            text = parse_xml(path, cfg, parsers.redaction)
        elif ext in ("html", "htm"):
            text = parse_html(path, cfg)
        elif ext in ("txt", "md"):
            text = parse_text(path, cfg)
        else:
            raise ParseError(f"unsupported extension '{ext}'")
    except ParseError:
        raise
    except Exception as e:
        raise ParseError(f"{type(e).__name__}: {e}") from e

    text = text.strip()

    # THE choke point: every parser's output passes here, and this is the only
    # place that dominates all five downstream consumers of full_text (the
    # files table, the file_versions archive, the classifier excerpt, the plain
    # chunk written into the shard metadata, and the chat answer).
    # Redacting in a parser, or in update_after_parse, would miss the others.
    if parsers.redaction.enabled:
        try:
            text, hits = redact_text(text, parsers.redaction)
        except Exception as e:
            # A bad config regex or a MemoryError must fail this one file, not
            # take the worker process down. This block sits outside the try
            # above, so without its own guard it would escape unwrapped.
            raise ParseError(f"redaction failed: {type(e).__name__}: {e}") from e
        if hits and parsers.redaction.log_hits:
            # Counts only. A redaction module that logs the secret it redacted
            # is the same bug in a different file.
            logger.info("Redacted %d secret-like value(s) in %s", hits, path)

    # Redact BEFORE the empty check, so a document that is 100% secret reports
    # as empty rather than indexing a wall of placeholders.
    if not text:
        raise EmptyContentError(EMPTY_MESSAGE)
    return ParsedDocument(text=text, media=media, media_stats=counters)


def extract_text(
    abspath: str, extension: str, parsers: ParsersConfig, media_cfg: MediaConfig | None = None
) -> str:
    """Text-only view of extract_document (callers that ignore media)."""
    return extract_document(abspath, extension, parsers, media_cfg).text
