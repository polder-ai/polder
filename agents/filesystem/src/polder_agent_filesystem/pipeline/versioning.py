"""Pipeline versioning for the filesystem agent.

Three independent version axes drive selective reprocessing:

- ``PARSER_VERSIONS[ext]``: bump when the parser for that extension changes
  how ``full_text`` comes out. Triggers re-parse + re-classify + re-embed for
  files with that extension only.
- ``CLASSIFICATION_VERSION``: bump when the domain taxonomy, the prompt, or the
  classifier model changes the domain outcome. Triggers re-classify only
  (``full_text`` is reused, parsing is skipped).
- ``EMBEDDING_VERSION`` lives in ``rag/versioning.py`` (same pattern).

Do NOT bump for: server/UI changes, logging, scheduler tweaks, retry tuning,
refactors that leave output identical, or test-only changes.

Every bump MUST add a dated entry to the matching ``*_HISTORY`` dict. The
entries up to the public release are condensed from the agent's pre-release
history; the version numbers are kept so existing databases stay comparable.
"""

# Shared history text: one change bumped every pre-existing extension at once,
# because redaction hooks the extract_text choke point that all of them pass
# through. Bumping only the extensions where a credential was *found* would
# reason from file names to a conclusion about content, and would make the
# corpus-wide claim silently untrue.
_REDACTION_BUMP = (
    "2026-07-15 — secret redaction at the extract_text choke point "
    "(processor/redaction.py): machine-shaped secrets (PEM blocks, JWTs, "
    "connection strings, labeled key/value pairs including prose separators) "
    "are replaced with ****** in full_text. Known limits, pinned as tests in "
    "tests/test_redaction.py: a password in prose far from its label, and a "
    "spreadsheet column whose header sits on another row, are NOT caught; those "
    "rely on sources.exclude_patterns instead."
)

# Shared history text: one change altered full_text for the three OOXML/PDF
# parsers at once. .doc/.xls were not bumped at the time because their output
# stayed byte-identical; see _LEGACY_MEDIA_BUMP below.
_MEDIA_HARVEST_BUMP = (
    "2026-08-11 — embedded image harvesting. Raster images inside the document "
    "are always harvested (previously only OCR'd in the zero-text fallback): the "
    "bytes go to the content-addressed media store (media.dir) and full_text "
    "gains an image marker with the first OCR characters at the position of the "
    "image, appended to that page's block for PDFs and as trailing blocks for "
    "docx/xlsx. The embedder sees the OCR content in place, and index_manager "
    "maps the markers to per-chunk images[] metadata so a client can show the "
    "screenshots that belong to a citation. Harvest filters live in the media: "
    "configuration section."
)

# Shared history text: everything that moved full_text for this agent in that
# round landed in ONE bump on purpose, because every bump costs a re-ingest.
_RELEVANCE_CAP_BUMP = (
    "2026-08-12 — relevance-based image selection and a page-render fallback. "
    "The harvest cap no longer keeps the first N images in document order: every "
    "image that passes the filters becomes a candidate, and the cap keeps images "
    "WITH OCR text before images without, then by area descending, spread over "
    "at most ceil(cap / pages_with_images) per page (relaxed when that would "
    "leave the cap unfilled). The cap is per extension: media.max_per_doc, with "
    "media.max_per_doc_pdf overriding it for PDFs. Markers stay in DOCUMENT "
    "order in full_text; only the choice of surviving images is ranked, and PDF "
    "image names are numbered over the selected set. A PDF page with neither a "
    "text layer nor an extractable image (CCITT/JBIG2 scans that "
    "page.get_images() never surfaces) is rendered whole (grayscale, "
    "parsers.ocr.dpi, at most 4000 px on the longest side) and harvested as a "
    "page image under the same filters and cap. Switchable through "
    "media.page_render_fallback."
)

# Shared history text: .doc/.xls gain images for the FIRST time. Their v2
# output carried no markers at all, so every one of them re-parses.
_LEGACY_MEDIA_BUMP = (
    "2026-08-12 — image harvesting for legacy .doc/.xls: parse_legacy_office "
    "routes the media config into the .docx/.xlsx that LibreOffice produces, so "
    "these files gain image markers and media store entries, with the same "
    "selection as their OOXML equivalents (see the pdf/docx/xlsx v4 entry)."
)

# Shared history text: like _REDACTION_BUMP, this change sits at the
# extract_text choke point (and in the JSON/XML flattener), so every extension
# re-parses and secrets the earlier patterns missed leave full_text.
_LABELED_REDACTION_BUMP = (
    "2026-11-13 — labeled credential forms (issue #1): the key/value patterns "
    "match labels at the end of a compound word (beheerwachtwoord, "
    "Inlogwachtwoord), plurals (wachtwoorden, passwords, credentials, tokens, "
    "secrets, API keys), the Dutch shorthand 'ww', 'API key' with a space, "
    "'API-sleutel', toegangscode and pincode. After ':', '=' or '|' the value is "
    "always redacted; after the prose separators 'is' and 'wordt' a letters-only "
    "first word that starts with a lowercase letter and is followed by "
    "punctuation or another word is spared ('Het wachtwoord is verlopen sinds "
    "maandag'), which removes earlier false positives. A separate pattern "
    "redacts numeric codes of four or more digits, also with up to four words "
    "between label and separator, on the next line, or after a bare 'PIN:'. "
    "Key-aware redaction redacts all-digit values of min_pin_len digits under "
    "keys ending in pincode, toegangscode or pin. Operator note: this re-parse "
    "moves the old, unredacted full_text into file_versions, where "
    "'polder-filesystem-pipeline --rollback' would restore it; after the first "
    "run, run 'polder-filesystem-purge-full-text --yes' and "
    "'polder-filesystem-rebuild-index --force-full'."
)

# Shared history text: every marker and label the parsers write into full_text
# moved to plain English in ONE bump, so an existing index is re-parsed once.
# txt/md write no markers and keep their version.
_NEUTRAL_MARKERS_BUMP = (
    "2026-11-29 — language-neutral markers in full_text: every marker and label "
    "the parsers write was Dutch and is now plain English. Image markers read "
    "'[image: name — OCR excerpt]', PDF page headers '[page N]' and "
    "'[page N (OCR)]', the OCR-only image blocks of docx/xlsx '[image N (OCR)]', "
    "and harvested PDF images are named 'pageN-imageM.png' and 'pageN-scan.png'. "
    "HTML titles are labeled '[title]'. The structured flattener writes 'flow "
    "overview', 'node i of N', 'connected to', 'receives from', 'unknown node', "
    "'api overview', 'required', '(part N)' and the default block title "
    "'contents'. rag.index_manager only reads the new image marker, so the "
    "re-parse this bump triggers is what keeps per-chunk images[] in the rebuilt "
    "shards."
)

# Shared history text: .doc/.xls stopped depending on LibreOffice. Both extensions get the
# same entry because the change is the same: a built-in reader (processor/legacy_office.py)
# replaces the LibreOffice pre-conversion unless parsers.<ext>.method is "libreoffice".
_NATIVE_LEGACY_BUMP = (
    "2026-12-07 — built-in readers (issue #237): .doc (Word 97+) is read through its "
    "piece table (olefile) and .xls (BIFF5 and newer) through its BIFF records, so neither needs "
    "LibreOffice any more; parsers.<ext>.method defaults to 'native', 'libreoffice' stays "
    "an opt-in. full_text changes: a .doc holds the main story only (footnotes, headers "
    "and text boxes are left out), with blank-line paragraph breaks and ' | ' between "
    "table cells; an .xls reads like an .xlsx ('[sheet: name]' blocks, ' | ' between cell "
    "values). The built-in readers harvest no images, so image markers of the "
    "LibreOffice route are gone from these files. Encrypted files, Word 6.0/95 and older "
    "and Excel 4.0 and older raise a distinct unsupported-format error instead of a "
    "LibreOffice conversion failure."
)

# Shared history text: .doc reaches parse_docx too, when it is a .docx saved under a .doc
# name and on the opt-in LibreOffice route, so its full_text moves with the .docx reader's.
_DOCX_BODY_ORDER_BUMP = (
    "2026-12-18 — document order for Word documents: parse_docx walks the body and writes "
    "paragraphs and tables in the order the document has them, instead of all paragraphs "
    "before all tables. Each paragraph and each table row keeps its text format (a stripped "
    "paragraph per block, ' | ' between cells, one block per table). A table now sits under "
    "its heading, so project calculations take a unit or currency from the table's own "
    "caption (#319) and retrieval chunks keep a table next to its heading. A .doc changes "
    "only when it is really a .docx or parsers.doc.method is 'libreoffice'; the built-in "
    "reader's output is unchanged."
)

# Shared history text: .doc reaches parse_docx on the same two routes as in
# _DOCX_BODY_ORDER_BUMP, so its full_text moves with the .docx reader's again.
_DOCX_ALL_STORIES_BUMP = (
    "2026-12-21 — all text a Word reader sees (issues #354, #463): parse_docx reads the "
    "document through polder_sdk.docx_text. The body now includes text inside content controls "
    "(w:sdt), custom XML, tracked insertions and moves (the new place; tracked deletions and the "
    "old place stay out), smart tags, simple fields, nested tables, and text boxes (each text "
    "box's paragraphs as blocks after the paragraph that anchors it; the mc:Fallback VML copy is "
    "not read, so a text box counts once). Header parts come before the body and footer parts "
    "after it, each part once and a block repeated across headers and footers once; then "
    "footnotes, endnotes and comments (separator notes left out). Every .docx is read again, "
    "and a .doc when it is really a .docx or parsers.doc.method is 'libreoffice'; the built-in "
    ".doc reader's output is unchanged."
)

# Shared history text: .doc reaches parse_docx on the same two routes as in
# _DOCX_BODY_ORDER_BUMP, so its full_text moves with the .docx reader's again.
_DOCX_LETTERHEAD_OCR_BUMP = (
    "2026-12-25 — OCR under a letterhead (issue #511): since version 8 a word in a header, "
    "footer, note, comment, or text box stopped the OCR of the images in a document whose body "
    "has no text, so of a scan under a letterhead at most the image marker's excerpt was "
    "indexed. Only text in the body itself, outside text boxes, stops OCR now; the full OCR "
    "text follows the letterhead's text. Every .docx is read again, because the stored row does "
    "not tell which files are affected, and a .doc when it is really a .docx or "
    "parsers.doc.method is 'libreoffice'; the built-in .doc reader's output is unchanged."
)

# Shared text of the 0.2.0 round: like _LABELED_REDACTION_BUMP this change sits at the extract_text
# choke point, so every extension re-parses. The extensions whose parser changed in that round too
# have it in the entry of that change: one bump per extension.
_TABLE_REDACTION = (
    "secret redaction reads table rows (issue #297): a password, an access code, a PIN or an SNMP "
    "community string is also replaced in the next filled cell of its row ('Pincode |  | 8812'), "
    "and an empty cell after such a label no longer hides the first cell of the next row. Under a "
    "password heading and next to a password label in a table, values of fewer than eight "
    "characters and of several words are replaced too, unless they read as a word or a remark. "
    "Operator note: as with the labeled forms of 2026-11-13, the old full_text moves into "
    "file_versions; 'polder-filesystem-purge-full-text --yes' removes it."
)
_TABLE_REDACTION_BUMP = "2026-12-27 — " + _TABLE_REDACTION

_XLS_TABLE_BUMP = _TABLE_REDACTION_BUMP + (
    " Also in this bump: a row has a cell for every column its sheet uses, as in version 7 of "
    "xlsx, whichever reader reads the file."
)

# Shared start of the entries of the 0.2.0 round (issues #297, #352, #472): one bump per extension.
_STRUCTURE = "2026-12-27 — headings and tables keep their shape in full_text (issue #297): "

_PDF_STRUCTURE_BUMP = _STRUCTURE + (
    "a line that equals a bookmark title gets a '#' prefix for its level, and a title that is no "
    "line of its page is put after '[page N]'. A table is a block of 'a | b' rows with its empty "
    "cells kept, read from the positions of the words (processor/pdf_tables.py), so a calculation "
    "finds the price in a row with several numbers (issue #352); a table whose columns are not "
    "certain keeps its plain lines. Also in this bump (issue #472): pages are rendered for OCR, "
    "and pages pypdf cannot decode are read, with pdfium instead of PyMuPDF, so scans need no "
    "AGPL extra; rendered page images get new ids and are read with OCR once more. The scanned "
    "pages of a PDF that has text on other pages are read with OCR too. And " + _TABLE_REDACTION
)

# .doc reaches parse_docx on the same two routes as in _DOCX_BODY_ORDER_BUMP.
_DOCX_STRUCTURE_BUMP = _STRUCTURE + (
    "a heading of the body is a '#' to '######' line, by its outline level or its style (also "
    "through the styles it is based on), never by its looks. A .doc changes only when it is "
    "really a .docx or parsers.doc.method is 'libreoffice'; the built-in reader's output is "
    "unchanged. Also in this bump: " + _TABLE_REDACTION
)

_XLSX_STRUCTURE_BUMP = _STRUCTURE + (
    "a row has a cell for every column its sheet uses, empty ones included, so a value stays in "
    "its column. A sheet with fewer than one in five cells filled is written as before. Also in "
    "this bump: " + _TABLE_REDACTION
)

_HTML_STRUCTURE_BUMP = _STRUCTURE + (
    "every '[h1]' to '[h4]' starts a new block, and a table is a block of its own with one "
    "'a | b' line per row (a cell that spans columns or rows is repeated) instead of one line "
    "per cell. A title no longer replaces the text of a page without structural tags. Also in "
    "this bump: " + _TABLE_REDACTION
)

# Version per file extension: bump the single extension whose parser changed.
PARSER_VERSIONS: dict[str, int] = {
    "pdf": 7,
    "docx": 10,
    "xlsx": 7,
    "doc": 10,
    "xls": 7,
    "json": 4,
    "xml": 4,
    "xsl": 4,
    "xslt": 4,
    "html": 4,
    "htm": 4,
    "txt": 3,
    "md": 3,
}

PARSER_VERSION_HISTORY: dict[str, dict[int, str]] = {
    "pdf": {
        1: "2026-07-08 — initial pypdf extractor (page-prefixed text)",
        2: _REDACTION_BUMP,
        3: _MEDIA_HARVEST_BUMP,
        4: _RELEVANCE_CAP_BUMP,
        5: _LABELED_REDACTION_BUMP,
        6: _NEUTRAL_MARKERS_BUMP,
        7: _PDF_STRUCTURE_BUMP,
    },
    "docx": {
        1: "2026-07-08 — initial python-docx extractor (paragraphs + tables)",
        2: _REDACTION_BUMP,
        3: _MEDIA_HARVEST_BUMP,
        4: _RELEVANCE_CAP_BUMP,
        5: _LABELED_REDACTION_BUMP,
        6: _NEUTRAL_MARKERS_BUMP,
        7: _DOCX_BODY_ORDER_BUMP,
        8: _DOCX_ALL_STORIES_BUMP,
        9: _DOCX_LETTERHEAD_OCR_BUMP,
        10: _DOCX_STRUCTURE_BUMP,
    },
    "xlsx": {
        1: "2026-07-08 — initial openpyxl extractor (read-only, per-sheet rows)",
        2: _REDACTION_BUMP,
        3: _MEDIA_HARVEST_BUMP,
        4: _RELEVANCE_CAP_BUMP,
        5: _LABELED_REDACTION_BUMP,
        6: _NEUTRAL_MARKERS_BUMP,
        7: _XLSX_STRUCTURE_BUMP,
    },
    "doc": {
        1: "2026-07-08 — initial LibreOffice headless pre-conversion (optional)",
        2: _REDACTION_BUMP,
        3: _LEGACY_MEDIA_BUMP,
        4: _LABELED_REDACTION_BUMP,
        5: _NEUTRAL_MARKERS_BUMP,
        6: _NATIVE_LEGACY_BUMP,
        7: _DOCX_BODY_ORDER_BUMP,
        8: _DOCX_ALL_STORIES_BUMP,
        9: _DOCX_LETTERHEAD_OCR_BUMP,
        10: _DOCX_STRUCTURE_BUMP,
    },
    "xls": {
        1: "2026-07-08 — initial LibreOffice headless pre-conversion (optional)",
        2: _REDACTION_BUMP,
        3: _LEGACY_MEDIA_BUMP,
        4: _LABELED_REDACTION_BUMP,
        5: _NEUTRAL_MARKERS_BUMP,
        6: _NATIVE_LEGACY_BUMP,
        7: _XLS_TABLE_BUMP,
    },
    "json": {
        1: "2026-07-15 — initial structure-aware flattener (structured.py): shape "
        "detection for Node-RED flows and OpenAPI/Swagger, generic leaf-path "
        "fallback, JSONL fallback, blocks packed under block_max_chars",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _TABLE_REDACTION_BUMP,
    },
    "xml": {
        1: "2026-07-15 — initial structure-aware flattener via defusedxml (XML "
        "normalized to the same node model as JSON: @attributes, #text, repeated "
        "siblings as lists); refuses remote-desktop connection-manager credential stores",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _TABLE_REDACTION_BUMP,
    },
    "xsl": {
        1: "2026-07-15 — same parser as xml (XSL is XML)",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _TABLE_REDACTION_BUMP,
    },
    "xslt": {
        1: "2026-07-15 — same parser as xml (XSLT is XML)",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _TABLE_REDACTION_BUMP,
    },
    "html": {
        1: "2026-07-15 — initial BeautifulSoup text extractor (script/style "
        "stripped, headings kept as [h1..h4] section markers)",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _HTML_STRUCTURE_BUMP,
    },
    "htm": {
        1: "2026-07-15 — same parser as html",
        2: _LABELED_REDACTION_BUMP,
        3: _NEUTRAL_MARKERS_BUMP,
        4: _HTML_STRUCTURE_BUMP,
    },
    "txt": {
        1: "2026-11-13 — initial plain-text reader (UTF-8/UTF-16 BOM/cp1252, line "
        "endings normalized, NUL-byte files reported as not text)",
        2: _LABELED_REDACTION_BUMP,
        3: _TABLE_REDACTION_BUMP,
    },
    "md": {
        1: "2026-11-13 — same reader as txt; Markdown is kept as written, not rendered",
        2: _LABELED_REDACTION_BUMP,
        3: _TABLE_REDACTION_BUMP,
    },
}

# Bump when the domain taxonomy, the prompt, or the classifier model changes the outcome.
CLASSIFICATION_VERSION: int = 11

CLASSIFICATION_VERSION_HISTORY: dict[int, str] = {
    1: "2026-07-08 — initial domain taxonomy with a keyword pre-pass and Ollama "
    "JSON classification",
    2: "2026-07-09 — taxonomy extended from recurring potential-domain suggestions",
    3: "2026-07-10 — taxonomy extended from recurring potential-domain suggestions",
    4: "2026-07-10 — taxonomy extended (suggestions consolidated into domains with "
    "substring-safe, anchored keywords and path hints); the suggested_new_domain "
    "example in the prompt no longer names existing keys",
    5: "2026-07-14 — taxonomy extended; taxonomy moved from the main configuration "
    "to a separate file (domains.known_file, a content-identical move); path hints "
    "anchored so a domain folder also matches as the FIRST path segment",
    6: "2026-07-14 — taxonomy extended and keywords refined from the potential-domains backlog",
    7: "2026-07-15 — taxonomy extended; segment-anchored path hints so a specific "
    "sub-folder hint takes precedence over a broader folder hint (path hints also "
    "match file names, so bare terms are avoided)",
    8: "2026-07-21 — LLM key canonicalization: emitted keys resolve through "
    "punctuation-insensitive normalization plus a conservative fuzzy match "
    "(>= 6 chars, ratio >= 0.9), and a 'suggested new domain' that resolves to an "
    "existing key is adopted instead of logged when the domain field is unusable "
    "or the fallback. The review CSV header is rewritten when the file exists but "
    "is empty (a cleared 0-byte CSV silently broke DictReader dedup)",
    9: "2026-07-21 — sub-folder path-hint precedence extended to resolve a "
    "structural tie between two folder hints",
    10: "2026-08-25 — classifier.structured_output: `domain` is pinned to the "
    "taxonomy enum through an Ollama JSON schema instead of free-form "
    'format="json" with fuzzy repair afterwards. In the same bump, because it '
    "shares the re-classification: classifier.num_ctx is sent explicitly, and "
    "_compute_input_hash includes the format, so toggling the flag no longer "
    "yields a silent cache hit. suggested_new_domain stays deliberately "
    "unconstrained, otherwise the taxonomy could never grow",
    11: "2026-08-26 — follow-up to the v10 enum, which moved the noise to the two "
    "fields that stayed free (Ollama enforces only the TYPE of a field under "
    "structured output, never a numeric range). (a) confidence: _parse_confidence "
    "accepts only a finite value in (0, 1] and returns None otherwise; the "
    "confidence gate only applies to a filled-in value, and "
    "ClassificationResult.confidence became float | None. (b) "
    "_is_plausible_domain_key keeps prompt placeholders, field names, JSON "
    "fragments, and file-name pieces out of the potential-domains backlog. (c) a "
    "suggestion that is already a KEYWORD of an existing domain adopts that "
    "domain instead of filling the backlog",
}


def parser_version_for(extension: str) -> int:
    """Current parser version for an extension (0 when unknown)."""
    return PARSER_VERSIONS.get(extension.lower().lstrip("."), 0)


def needs_reparse(stored_version: int | None, extension: str) -> bool:
    """True when the stored parser version is missing or older than current."""
    if stored_version is None:
        return True
    return stored_version < parser_version_for(extension)


def needs_reclassify(stored_version: int | None) -> bool:
    """True when the stored classification version is missing or older."""
    if stored_version is None:
        return True
    return stored_version < CLASSIFICATION_VERSION


def is_from_newer_version(
    stored_parser: int | None, extension: str, stored_classification: int | None
) -> bool:
    """True when stored versions exceed the current code versions.

    Signals a downgrade / rolled-back deploy; such files are skipped with a
    warning rather than silently reprocessed with older logic.
    """
    if stored_parser is not None and stored_parser > parser_version_for(extension):
        return True
    return stored_classification is not None and stored_classification > CLASSIFICATION_VERSION
