"""Version predicate tests (None/lower/equal/higher semantics)."""

from polder_agent_filesystem.pipeline.versioning import (
    CLASSIFICATION_VERSION,
    CLASSIFICATION_VERSION_HISTORY,
    PARSER_VERSION_HISTORY,
    PARSER_VERSIONS,
    is_from_newer_version,
    needs_reclassify,
    needs_reparse,
    parser_version_for,
)
from polder_agent_filesystem.rag.versioning import (
    EMBEDDING_VERSION,
    EMBEDDING_VERSION_HISTORY,
    needs_re_embedding,
)


def test_history_contains_current_versions():
    assert CLASSIFICATION_VERSION in CLASSIFICATION_VERSION_HISTORY
    assert EMBEDDING_VERSION in EMBEDDING_VERSION_HISTORY
    for ext, version in PARSER_VERSIONS.items():
        assert version in PARSER_VERSION_HISTORY[ext], f"missing history for {ext}"


def test_parser_version_for_unknown_extension():
    assert parser_version_for("exe") == 0
    assert parser_version_for(".PDF") == PARSER_VERSIONS["pdf"]


def test_needs_reparse_semantics():
    current = PARSER_VERSIONS["pdf"]
    assert needs_reparse(None, "pdf") is True
    assert needs_reparse(current - 1, "pdf") is True
    assert needs_reparse(current, "pdf") is False


def test_needs_reclassify_semantics():
    assert needs_reclassify(None) is True
    assert needs_reclassify(CLASSIFICATION_VERSION - 1) is True
    assert needs_reclassify(CLASSIFICATION_VERSION) is False


def test_needs_re_embedding_semantics():
    assert needs_re_embedding(None) is True
    assert needs_re_embedding(EMBEDDING_VERSION - 1) is True
    assert needs_re_embedding(EMBEDDING_VERSION) is False


def test_downgrade_detection():
    assert is_from_newer_version(PARSER_VERSIONS["pdf"] + 1, "pdf", None) is True
    assert is_from_newer_version(None, "pdf", CLASSIFICATION_VERSION + 1) is True
    assert is_from_newer_version(PARSER_VERSIONS["pdf"], "pdf", CLASSIFICATION_VERSION) is False


def test_labeled_redaction_bump_covers_every_extension():
    """Issue #1 changed the redaction at the extract_text choke point that every
    parser passes through, so every extension re-parses and already indexed
    secrets leave full_text. A version that skips an extension would keep its
    secrets in the index."""
    from polder_agent_filesystem.pipeline.versioning import _LABELED_REDACTION_BUMP

    for ext, history in PARSER_VERSION_HISTORY.items():
        bumped = [v for v, text in history.items() if text is _LABELED_REDACTION_BUMP]
        assert len(bumped) == 1, f"{ext}: no labeled-redaction bump"
        assert bumped[0] > 1, f"{ext}: the bump must follow the initial version"
        assert bumped[0] <= PARSER_VERSIONS[ext]


def test_neutral_marker_bump_covers_every_extension_that_writes_markers():
    """The Dutch-to-English marker rename changed full_text for every parser
    that writes a marker or label; an extension without the bump would keep
    serving the old markers, and rag.index_manager no longer reads the old
    image marker. txt/md write none and keep their version."""
    from polder_agent_filesystem.pipeline.versioning import _NEUTRAL_MARKERS_BUMP

    for ext, history in PARSER_VERSION_HISTORY.items():
        bumped = [v for v, text in history.items() if text is _NEUTRAL_MARKERS_BUMP]
        if ext in ("txt", "md"):
            assert bumped == [], f"{ext}: writes no markers, needs no re-parse"
            continue
        # Later bumps may follow (the doc/xls native readers); the rename must be in history.
        assert len(bumped) == 1, f"{ext}: no neutral-marker bump"
        assert bumped[0] <= PARSER_VERSIONS[ext]


def test_native_legacy_readers_bump_doc_and_xls_to_the_current_version():
    """Issue #237: .doc/.xls output changed when the built-in readers replaced LibreOffice
    as the default, so both re-parse once; no other extension is touched by that change."""
    from polder_agent_filesystem.pipeline.versioning import _NATIVE_LEGACY_BUMP

    for ext in ("doc", "xls"):
        # Later bumps may follow (the docx body order for .doc); this one stays at version 6.
        assert PARSER_VERSIONS[ext] >= 6
        assert PARSER_VERSION_HISTORY[ext][6] is _NATIVE_LEGACY_BUMP
    for ext, history in PARSER_VERSION_HISTORY.items():
        if ext not in ("doc", "xls"):
            assert _NATIVE_LEGACY_BUMP not in history.values()


def test_docx_body_order_bump_covers_docx_and_doc_only():
    """Finding 29: parse_docx writes paragraphs and tables in body order, so every .docx
    re-parses, and so does .doc, which reaches parse_docx when it is a .docx under a .doc name
    or on the LibreOffice route. No other parser changed."""
    from polder_agent_filesystem.pipeline.versioning import _DOCX_BODY_ORDER_BUMP

    for ext in ("docx", "doc"):
        # Later bumps may follow (#354/#463); this one stays at version 7.
        assert PARSER_VERSION_HISTORY[ext][7] is _DOCX_BODY_ORDER_BUMP
    for ext, history in PARSER_VERSION_HISTORY.items():
        if ext not in ("docx", "doc"):
            assert _DOCX_BODY_ORDER_BUMP not in history.values()


def test_docx_all_stories_bump_covers_docx_and_doc_only():
    """#354/#463: parse_docx reads headers, footers, notes, comments, text boxes, content
    controls, and tracked insertions, so every .docx re-parses, and .doc with it (the same two
    routes to parse_docx). No other parser changed."""
    from polder_agent_filesystem.pipeline.versioning import _DOCX_ALL_STORIES_BUMP

    for ext in ("docx", "doc"):
        # Later bumps may follow (#511); this one stays at version 8.
        assert PARSER_VERSIONS[ext] >= 8
        assert PARSER_VERSION_HISTORY[ext][8] is _DOCX_ALL_STORIES_BUMP
    for ext, history in PARSER_VERSION_HISTORY.items():
        if ext not in ("docx", "doc"):
            assert _DOCX_ALL_STORIES_BUMP not in history.values()


def test_docx_letterhead_ocr_bump_covers_docx_and_doc_only():
    """#511: a letterhead no longer stops the OCR of a scan, so every .docx re-parses, and .doc
    with it (the same two routes to parse_docx). No other parser changed."""
    from polder_agent_filesystem.pipeline.versioning import _DOCX_LETTERHEAD_OCR_BUMP

    for ext in ("docx", "doc"):
        # Later bumps may follow (#297); this one stays at version 9.
        assert PARSER_VERSIONS[ext] >= 9
        assert PARSER_VERSION_HISTORY[ext][9] is _DOCX_LETTERHEAD_OCR_BUMP
    for ext, history in PARSER_VERSION_HISTORY.items():
        if ext not in ("docx", "doc"):
            assert _DOCX_LETTERHEAD_OCR_BUMP not in history.values()


def test_structure_bump_covers_every_parser_that_writes_headings_or_tables():
    """#297/#352/#472: headings and tables keep their shape, so these files are read again once;
    the parsers whose text did not change get the redaction entry of the same release only."""
    assert {ext: PARSER_VERSIONS[ext] for ext in ("pdf", "docx", "doc", "xlsx", "html", "htm")} == {
        "pdf": 7,
        "docx": 10,
        "doc": 10,
        "xlsx": 7,
        "html": 4,
        "htm": 4,
    }
    for ext, history in PARSER_VERSION_HISTORY.items():
        bumped = [v for v, text in history.items() if "keep their shape in full_text" in text]
        changed = ext in ("pdf", "docx", "doc", "xlsx", "html", "htm")
        assert bumped == ([PARSER_VERSIONS[ext]] if changed else []), ext


def test_table_redaction_is_in_the_one_bump_of_every_extension():
    """#297: the redaction patterns changed for every parser, so an extension that keeps its
    version keeps readable secrets in the index. One step above 0.1.1 each, not two."""
    from polder_agent_filesystem.pipeline.versioning import _TABLE_REDACTION

    released = {"pdf": 6, "docx": 9, "xlsx": 6, "doc": 9, "xls": 6, "json": 3, "xml": 3}
    released |= {"xsl": 3, "xslt": 3, "html": 3, "htm": 3, "txt": 2, "md": 2}
    assert {ext: version - 1 for ext, version in PARSER_VERSIONS.items()} == released
    for ext, history in PARSER_VERSION_HISTORY.items():
        bumped = [version for version, text in history.items() if _TABLE_REDACTION in text]
        assert bumped == [PARSER_VERSIONS[ext]], ext


def test_the_xls_bump_covers_the_rows_of_both_readers():
    """The built-in reader and parse_xlsx (method "libreoffice") write the same rows."""
    entry = PARSER_VERSION_HISTORY["xls"][PARSER_VERSIONS["xls"]]
    assert "whichever reader reads the file" in entry
    assert "a cell for every column" in entry
