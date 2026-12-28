"""The text of a Word (.docx) document, in the order a reader meets it (issues #354 and #463).

python-docx's ``document.paragraphs`` and ``document.tables`` see only the direct ``w:p`` and
``w:tbl`` children of the body. Text the user sees elsewhere was never indexed: content controls
(``w:sdt``), tracked insertions (``w:ins``), custom XML (``w:customXml``), text boxes, headers,
footers, footnotes, endnotes, and comments. :func:`document_blocks` walks all of them:

* **Headers** first, then the **body**, then **footers**: every header and footer part a section
  references (default, first-page, and even-page variants), each part once, and a block that is
  identical to one an earlier header or footer already gave (a page number line, a classification
  label) once.
* Then **footnotes**, **endnotes**, and **comments**. Separator and continuation notes are left
  out.

Inside a story, paragraphs and tables come in document order. Content controls, custom XML,
tracked insertions and moves (the new place), smart tags, simple fields, and hyperlinks are read
through. Tracked deletions and the old place of a move are not: Word does not show them. In
``mc:AlternateContent`` only the first ``mc:Choice`` counts; the ``mc:Fallback`` repeats the same
text box as VML for older readers. A text box's paragraphs follow the paragraph that anchors it,
as blocks of their own.

Each body paragraph is one stripped block and each table one block of rows, a row being its cells
joined by ``" | "``, exactly the format python-docx's own ``Paragraph.text`` and ``_Cell.text``
give a plain document, so a document without these elements reads as it did before. A table row
uses python-docx's cell grid (a merged cell repeats per grid column, as it always did); a table
python-docx cannot read falls back to its raw text runs.

With ``headings=True`` a heading of the body becomes a Markdown heading line, ``#`` to ``######``.
Word itself says what a heading is: the paragraph's outline level, or else that of its style or
the style's built-in name ("heading 1", which a Dutch Word also writes for "Kop 1"), through the
styles it is based on. Bold or large text is never taken for a heading.

python-docx is imported on first use: the SDK does not depend on it, only the agents that read
Word files do. Parts that python-docx loads as plain bytes (footnotes, endnotes) are parsed with
python-docx's own parser, which resolves no entities. The returned text is document content: it is
data, never instructions, and is not logged.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from typing import Any

__all__ = ["body_blocks", "document_blocks", "has_body_text", "table_rows"]

logger = logging.getLogger(__name__)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_RELTYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"

_P = f"{_W}p"
_TBL = f"{_W}tbl"
_TR = f"{_W}tr"
_TC = f"{_W}tc"
_RUN = f"{_W}r"
_T = f"{_W}t"
_TXBX = f"{_W}txbxContent"
_ALTERNATE = f"{_MC}AlternateContent"
_CHOICE = f"{_MC}Choice"

# Elements that only wrap content the reader sees: walk straight through them, at every level
# (body, row, cell, paragraph). w:del and w:moveFrom are not here: Word does not show them.
_WRAPPERS = frozenset(
    f"{_W}{name}"
    for name in (
        "sdt",
        "sdtContent",
        "customXml",
        "ins",
        "moveTo",
        "smartTag",
        "fldSimple",
        "hyperlink",
        "dir",
        "bdo",
    )
)

# Subtrees whose text the reader does not see, or sees elsewhere already.
_HIDDEN = frozenset({f"{_W}del", f"{_W}moveFrom", f"{_MC}Fallback"})

# Run content as python-docx's CT_R.text renders it; anything else in a run adds nothing.
_RUN_CHARS = {f"{_W}tab": "\t", f"{_W}ptab": "\t", f"{_W}cr": "\n", f"{_W}noBreakHyphen": "-"}
_BR = f"{_W}br"
_BR_TYPE = f"{_W}type"

_HEADER_REF = f"{_W}headerReference"
_FOOTER_REF = f"{_W}footerReference"
_SECT_PR = f"{_W}sectPr"
_SECT_PR_CHANGE = f"{_W}sectPrChange"
_REL_ID = f"{_REL}id"

_FOOTNOTE = f"{_W}footnote"
_ENDNOTE = f"{_W}endnote"
_COMMENT = f"{_W}comment"
_NOTE_TYPE = f"{_W}type"

_P_PR = f"{_W}pPr"
_P_STYLE = f"{_W}pStyle"
_OUTLINE_LEVEL = f"{_W}outlineLvl"
_STYLE = f"{_W}style"
_STYLE_ID = f"{_W}styleId"
_NAME = f"{_W}name"
_BASED_ON = f"{_W}basedOn"
_VAL = f"{_W}val"
_HEADING_NAME = re.compile(r"heading ([1-9])", re.IGNORECASE)
#: The outline level that says "body text"; 0 to 8 are heading levels 1 to 9.
_BODY_TEXT = 9
#: Markdown has six heading levels; Word's 7 to 9 become the sixth.
_MAX_HEADING = 6


def _expand(el: Any) -> Iterator[Any]:
    """``el`` itself, or for a wrapper the elements it wraps (recursively), in document order."""
    tag = el.tag
    if tag == _ALTERNATE:
        choice = next((c for c in el if c.tag == _CHOICE), None)
        if choice is not None:
            for child in choice:
                yield from _expand(child)
    elif tag in _WRAPPERS:
        for child in el:
            yield from _expand(child)
    else:
        yield el


def _content(el: Any) -> Iterator[Any]:
    """The children of ``el`` with every wrapper opened, in document order."""
    for child in el:
        yield from _expand(child)


def _run_text(run: Any) -> str:
    """A ``w:r`` as python-docx renders it: text, tabs, line breaks, non-breaking hyphens."""
    parts: list[str] = []
    for child in run:
        tag = child.tag
        if tag == _T:
            parts.append(child.text or "")
        elif tag == _BR:
            # A page or column break is no character; a line break (the default) is.
            if child.get(_BR_TYPE, "textWrapping") == "textWrapping":
                parts.append("\n")
        elif tag in _RUN_CHARS:
            parts.append(_RUN_CHARS[tag])
    return "".join(parts)


def _paragraph_text(p: Any) -> str:
    """The paragraph's own text; text boxes it anchors are left to :func:`_text_boxes`."""
    return "".join(_run_text(item) for item in _content(p) if item.tag == _RUN)


def _text_boxes(el: Any) -> Iterator[Any]:
    """The outermost ``w:txbxContent`` elements under ``el``, in document order.

    Skips mc:Fallback (the VML copy of a DrawingML text box), tracked deletions, and moved-from
    text. A text box inside a text box is found when the outer one's paragraphs are walked.
    """
    for child in el:
        tag = child.tag
        if tag == _TXBX:
            yield child
        elif tag in _HIDDEN:
            continue
        elif tag == _ALTERNATE:
            choice = next((c for c in child if c.tag == _CHOICE), None)
            if choice is not None:
                yield from _text_boxes(choice)
        else:
            yield from _text_boxes(child)


def _child_value(el: Any, tag: str) -> str | None:
    """The ``w:val`` of the first ``tag`` child of ``el``."""
    child = None if el is None else el.find(tag)
    return None if child is None else child.get(_VAL)


def _outline_level(p_pr: Any) -> int | None:
    """The outline level a ``w:pPr`` sets (0 to 9), or None when it sets none."""
    value = _child_value(p_pr, _OUTLINE_LEVEL)
    if value is None or re.fullmatch(r"0*[0-9]", value) is None:
        return None
    return int(value)


def _style_level(style: Any) -> int | None:
    """The outline level a ``w:style`` has by itself: the one it sets, or that of its name."""
    level = _outline_level(style.find(_P_PR))
    if level is not None:
        return level
    named = _HEADING_NAME.fullmatch((_child_value(style, _NAME) or "").strip())
    return int(named.group(1)) - 1 if named else None


def _style_levels(document: Any) -> dict[str, int]:
    """The outline level of every paragraph style that has one, by style id.

    A style's own outline level wins, then its built-in name, then the style it is based on. A
    document whose styles python-docx cannot reach (a styles part of another content type, or two
    of them) has none: Word opens it, and its text must not be lost over its headings.
    """
    try:
        root = document.styles.element
    except Exception as e:  # AttributeError, KeyError, ValueError: it depends on the damage
        logger.debug("Unreadable styles (%s); no headings by style", type(e).__name__)
        return {}
    styles = {style.get(_STYLE_ID): style for style in root.iter(_STYLE) if style.get(_STYLE_ID)}
    levels: dict[str, int | None] = {}
    for style_id in styles:
        chain: list[str] = []
        current: str | None = style_id
        level: int | None = None
        # Up to a style with a level, or one seen before: also this chain's own, in a circle.
        while level is None and current is not None:
            if current not in styles or current in levels:
                break
            levels[current] = None
            chain.append(current)
            level = _style_level(styles[current])
            current = _child_value(styles[current], _BASED_ON)
        if level is None and current is not None:
            level = levels.get(current)
        levels.update(dict.fromkeys(chain, level))
    return {style_id: level for style_id, level in levels.items() if level is not None}


def _as_heading(p: Any, text: str, levels: Mapping[str, int]) -> str:
    """``text`` as a Markdown heading line when the paragraph ``p`` is a heading."""
    p_pr = p.find(_P_PR)
    level = _outline_level(p_pr)
    if level is None:
        level = levels.get(_child_value(p_pr, _P_STYLE) or "", _BODY_TEXT)
    if level >= _BODY_TEXT:
        return text
    return f"{'#' * min(level + 1, _MAX_HEADING)} {' '.join(text.split())}"


def _blocks(
    container: Any, parent: Any, out: list[str], levels: Mapping[str, int] | None = None
) -> None:
    """Append the stripped, non-empty blocks of a story (body, cell-less container) to ``out``.

    With ``levels`` (:func:`_style_levels`) its headings become Markdown heading lines; those in
    a text box do not, because a box stands beside the text and starts no section of it.
    """
    for item in _content(container):
        if item.tag == _P:
            text = _paragraph_text(item).strip()
            if text and levels is not None:
                text = _as_heading(item, text, levels)
            if text:
                out.append(text)
            for box in _text_boxes(item):
                _blocks(box, parent, out)
        elif item.tag == _TBL:
            rows = table_rows(item, parent)
            if rows:
                out.append("\n".join(rows))


def _cell_text(tc: Any, parent: Any) -> str:
    """A cell's text like python-docx's ``_Cell.text`` ("\\n" between its paragraphs, empty
    ones included), plus content controls, text boxes, and nested tables in place."""
    parts: list[str] = []
    for item in _content(tc):
        if item.tag == _P:
            parts.append(_paragraph_text(item))
            for box in _text_boxes(item):
                _blocks(box, parent, parts)
        elif item.tag == _TBL:
            rows = table_rows(item, parent)
            if rows:
                parts.append("\n".join(rows))
    return "\n".join(parts)


def _row_cells(tr: Any) -> list[Any]:
    """The ``w:tc`` elements of a row, through content controls and other wrappers."""
    return [item for item in _content(tr) if item.tag == _TC]


def _visible_text_runs(tbl: Any) -> list[str]:
    """The non-blank ``w:t`` texts of a table, outside deletions, moved-from text and fallbacks."""
    runs: list[str] = []
    for t in tbl.iter(_T):
        if not (t.text and t.text.strip()):
            continue
        if any(a.tag in _HIDDEN for a in t.iterancestors()):
            continue
        runs.append(t.text)
    return runs


def table_rows(tbl: Any, parent: Any = None) -> list[str]:
    """One ``" | "``-joined line per non-empty row of the ``w:tbl`` element ``tbl``.

    A row that is a direct child of the table, with no wrapped cells, goes through python-docx's
    cell grid, as before: a cell spanning columns repeats once per column, and a cell that
    continues a vertical merge repeats the text of the cell it continues. A row inside a content
    control, or with cells inside one, has no place in that grid; its cells are read as they come.

    python-docx raises ValueError ("no tr above topmost tr in w:tbl") when a table's first row
    carries a vertical-merge continuation: structurally invalid, yet Word renders it and
    LibreOffice writes it when it converts a .doc. Losing the whole document over one such table
    costs every paragraph too, so that table falls back to its raw text runs: the grid is gone,
    the words stay retrievable. ``parent`` is the python-docx object the table belongs to.
    """
    from docx.table import Table

    rows: list[str] = []
    try:
        grid_rows = iter(Table(tbl, parent).rows)
        for child in tbl:
            if child.tag == _TR:
                row = next(grid_rows)  # grid rows are the direct w:tr children, in order
                if any(c.tag in _WRAPPERS or c.tag == _ALTERNATE for c in child):
                    row_tcs = [_row_cells(child)]
                else:
                    row_tcs = [[cell._tc for cell in row.cells]]
            else:
                row_tcs = [_row_cells(tr) for tr in _expand(child) if tr.tag == _TR]
            for tcs in row_tcs:
                cells = [_cell_text(tc, parent).strip() for tc in tcs]
                if any(cells):
                    rows.append(" | ".join(cells))
        return rows
    except ValueError as e:
        logger.debug("Unreadable table structure (%s); using raw text runs", e)
    runs = _visible_text_runs(tbl)
    return [" ".join(runs)] if runs else []


def body_blocks(document: Any) -> list[str]:
    """The body of a python-docx ``Document`` as text blocks, in document order."""
    out: list[str] = []
    _blocks(document.element.body, document, out)
    return out


def has_body_text(document: Any) -> bool:
    """Whether the body holds visible text of its own, outside text boxes.

    Headers, footers, notes, comments, and text boxes do not count: they are where a letterhead
    lives, and a page that has nothing else is a scan or a screenshot. Stops at the first word.
    """
    outside = _HIDDEN | {_TXBX}
    return any(
        t.text and t.text.strip() and not any(a.tag in outside for a in t.iterancestors())
        for t in document.element.body.iter(_T)
    )


def _part_root(part: Any) -> Any:
    """The root element of a package part, or None when its XML does not parse."""
    element = getattr(part, "element", None)
    if element is not None:
        return element
    from docx.oxml.parser import parse_xml  # python-docx's parser: resolve_entities=False

    try:
        return parse_xml(part.blob)
    except (SyntaxError, ValueError) as e:  # lxml's XMLSyntaxError is a SyntaxError
        logger.debug("Unreadable part %s (%s); skipped", getattr(part, "partname", "?"), e)
        return None


def _header_footer_parts(document: Any) -> tuple[list[Any], list[Any]]:
    """The header and footer parts the document's sections reference, each part once."""
    related = document.part.related_parts
    headers: list[Any] = []
    footers: list[Any] = []
    seen: set[str] = set()
    for sect in document.element.body.iter(_SECT_PR):
        holder = sect.getparent()
        if holder is not None and holder.tag == _SECT_PR_CHANGE:
            continue  # the section's properties before a tracked change
        for ref in sect:
            if ref.tag == _HEADER_REF:
                target = headers
            elif ref.tag == _FOOTER_REF:
                target = footers
            else:
                continue
            part = related.get(ref.get(_REL_ID))
            if part is None or str(part.partname) in seen:
                continue
            seen.add(str(part.partname))
            target.append(part)
    return headers, footers


def _related_roots(document: Any, reltype: str) -> Iterator[Any]:
    """Root elements of the document's internal parts of one relationship type."""
    for rel in document.part.rels.values():
        if rel.is_external or rel.reltype != _RELTYPE + reltype:
            continue
        root = _part_root(rel.target_part)
        if root is not None:
            yield root


def document_blocks(document: Any, *, headings: bool = False) -> list[str]:
    """All text of a python-docx ``Document`` as blocks: headers, body, footers, footnotes,
    endnotes, comments. See the module docstring for what each part contributes, and for
    ``headings``."""
    headers, footers = _header_footer_parts(document)
    out: list[str] = []
    seen: set[str] = set()

    def add_unique(parts: list[Any]) -> None:
        for part in parts:
            root = _part_root(part)
            if root is None:
                continue
            blocks: list[str] = []
            _blocks(root, document, blocks)
            for block in blocks:
                if block not in seen:
                    seen.add(block)
                    out.append(block)

    add_unique(headers)
    _blocks(document.element.body, document, out, _style_levels(document) if headings else None)
    add_unique(footers)
    for reltype, note_tag in (("footnotes", _FOOTNOTE), ("endnotes", _ENDNOTE)):
        for root in _related_roots(document, reltype):
            for note in root:
                if note.tag == note_tag and note.get(_NOTE_TYPE, "normal") == "normal":
                    _blocks(note, document, out)
    for root in _related_roots(document, "comments"):
        for comment in root:
            if comment.tag == _COMMENT:
                _blocks(comment, document, out)
    return out
