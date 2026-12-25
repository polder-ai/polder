"""parse_docx reads all text a Word reader sees, in reading order (issues #354 and #463).

Every fixture is a synthetic .docx built in the test: python-docx writes a blank document, then
the test replaces ``word/document.xml`` with its own body and adds header, footer, footnote,
endnote, and comment parts as raw XML. No real document is read.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from polder_agent_filesystem.config import ParserExtensionConfig, ParsersConfig
from polder_agent_filesystem.processor.parser_registry import extract_text

_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)
_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

# Part file name -> (content type suffix, relationship type suffix, root tag).
_PART_KINDS = {
    "header": ("header+xml", "header", "hdr"),
    "footer": ("footer+xml", "footer", "ftr"),
    "footnotes": ("footnotes+xml", "footnotes", "footnotes"),
    "endnotes": ("endnotes+xml", "endnotes", "endnotes"),
    "comments": ("comments+xml", "comments", "comments"),
}


@pytest.fixture
def parsers() -> ParsersConfig:
    return ParsersConfig(extensions={"docx": ParserExtensionConfig(enabled=True)})


def _p(text: str) -> str:
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _write_docx(path: Path, body: str, parts: dict[str, tuple[str, str]] | None = None) -> None:
    """A .docx whose body is ``body`` (inner XML of w:body) plus extra parts.

    ``parts`` maps a relationship id to (part name such as ``header1``, inner XML of its root);
    the kind of part is the name without its trailing digits.
    """
    import docx

    blank = io.BytesIO()
    docx.Document().save(blank)
    with zipfile.ZipFile(blank) as src:
        members = {name: src.read(name) for name in src.namelist()}

    types = members["[Content_Types].xml"].decode("utf-8")
    rels = members["word/_rels/document.xml.rels"].decode("utf-8")
    for rid, (name, inner) in (parts or {}).items():
        ct, rt, root = _PART_KINDS[name.rstrip("0123456789")]
        members[f"word/{name}.xml"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f"<w:{root} {_NS}>{inner}</w:{root}>"
        ).encode()
        types = types.replace(
            "</Types>",
            f'<Override PartName="/word/{name}.xml" ContentType="{_CT}.{ct}"/></Types>',
        )
        rels = rels.replace(
            "</Relationships>",
            f'<Relationship Id="{rid}" Type="{_RT}/{rt}" Target="{name}.xml"/></Relationships>',
        )
    members["[Content_Types].xml"] = types.encode()
    members["word/_rels/document.xml.rels"] = rels.encode()
    members["word/document.xml"] = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<w:document {_NS}><w:body>{body}</w:body></w:document>"
    ).encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in members.items():
            out.writestr(name, data)


def _text_box(text: str) -> str:
    """A DrawingML text box with its VML fallback copy, as Word writes it."""
    content = f"<w:txbxContent>{_p(text)}</w:txbxContent>"
    return (
        "<w:r><mc:AlternateContent>"
        '<mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic><a:graphicData>'
        f"<wps:wsp><wps:txbx>{content}</wps:txbx></wps:wsp>"
        "</a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict><v:shape><v:textbox>{content}</v:textbox></v:shape></w:pict>"
        "</mc:Fallback></mc:AlternateContent></w:r>"
    )


def _note(tag: str, note_id: str, text: str, note_type: str | None = None) -> str:
    kind = f' w:type="{note_type}"' if note_type else ""
    return f'<w:{tag} w:id="{note_id}"{kind}>{_p(text)}</w:{tag}>'


def _separators(tag: str) -> str:
    # Real separators hold w:separator runs; text here proves they are skipped by type.
    return _note(tag, "-1", "separatorword", "separator") + _note(
        tag, "0", "continuationword", "continuationSeparator"
    )


def test_every_story_in_reading_order(tmp_path: Path, parsers: ParsersConfig) -> None:
    """Headers, body, footers, footnotes, endnotes, comments: each word once, in that order."""
    table = (
        "<w:tbl><w:tr>"
        f"<w:tc>{_p('alpha')}</w:tc>"
        "<w:tc><w:sdt><w:sdtContent>"
        f"{_p('cellcontrolword')}"
        "</w:sdtContent></w:sdt></w:tc>"
        "</w:tr></w:tbl>"
    )
    body = (
        _p("Intro paragraph")
        + table
        + _p("After table")
        + "<w:sdt><w:sdtPr><w:alias w:val='Block'/></w:sdtPr><w:sdtContent>"
        + _p("blockcontrolword")
        + "</w:sdtContent></w:sdt>"
        + '<w:p><w:r><w:t xml:space="preserve">Inline </w:t></w:r>'
        + "<w:sdt><w:sdtContent><w:r><w:t>inlinecontrolword</w:t></w:r></w:sdtContent></w:sdt>"
        + "</w:p>"
        + '<w:p><w:ins w:id="1" w:author="A"><w:r><w:t>insertedword</w:t></w:r></w:ins>'
        + '<w:del w:id="2" w:author="A"><w:r><w:delText>deletedword</w:delText></w:r></w:del></w:p>'
        + '<w:customXml w:element="item">'
        + _p("customxmlword")
        + "</w:customXml>"
        + "<w:p><w:r><w:t>Anchor</w:t></w:r>"
        + _text_box("textboxword")
        + "</w:p>"
        + '<w:p><w:r><w:t>Body end</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
        # Section 1 ends here: header1 and footer1.
        + '<w:p><w:pPr><w:sectPr><w:headerReference w:type="default" r:id="rIdH1"/>'
        + '<w:footerReference w:type="default" r:id="rIdF1"/></w:sectPr></w:pPr></w:p>'
        # Section 2: its own default header, header1 again as first-page header.
        + '<w:sectPr><w:headerReference w:type="default" r:id="rIdH2"/>'
        + '<w:headerReference w:type="first" r:id="rIdH1"/>'
        + '<w:footerReference w:type="default" r:id="rIdF1"/></w:sectPr>'
    )
    parts = {
        "rIdH1": ("header1", _p("Confidential headerword")),
        "rIdH2": ("header2", _p("Confidential headerword") + _p("secondheaderword")),
        "rIdF1": ("footer1", _p("footerword")),
        "rIdFn": ("footnotes", _separators("footnote") + _note("footnote", "1", "footnoteword")),
        "rIdEn": ("endnotes", _separators("endnote") + _note("endnote", "1", "endnoteword")),
        "rIdCm": (
            "comments",
            '<w:comment w:id="0" w:author="A">' + _p("commentword") + "</w:comment>",
        ),
    }
    f = tmp_path / "stories.docx"
    _write_docx(f, body, parts)

    assert extract_text(str(f), "docx", parsers) == "\n\n".join(
        [
            "Confidential headerword",
            "secondheaderword",
            "Intro paragraph",
            "alpha | cellcontrolword",
            "After table",
            "blockcontrolword",
            "Inline inlinecontrolword",
            "insertedword",
            "customxmlword",
            "Anchor",
            "textboxword",
            "Body end",
            "footerword",
            "footnoteword",
            "endnoteword",
            "commentword",
        ]
    )


def test_tracked_deletion_and_moved_from_text_stay_out(
    tmp_path: Path, parsers: ParsersConfig
) -> None:
    body = (
        "<w:p><w:r><w:t>kept</w:t></w:r>"
        '<w:del w:id="1" w:author="A"><w:r><w:delText>deletedword</w:delText></w:r></w:del>'
        '<w:moveFrom w:id="2" w:author="A"><w:r><w:t>movedfromword</w:t></w:r></w:moveFrom>'
        '<w:moveTo w:id="3" w:author="A"><w:r><w:t> movedtoword</w:t></w:r></w:moveTo></w:p>'
    )
    f = tmp_path / "revisions.docx"
    _write_docx(f, body)

    assert extract_text(str(f), "docx", parsers) == "kept movedtoword"


def test_vml_only_text_box_and_nested_table_are_read(
    tmp_path: Path, parsers: ParsersConfig
) -> None:
    """A text box without mc:AlternateContent (older Word) still counts, and a table inside a
    cell keeps its rows in that cell."""
    nested = f"<w:tbl><w:tr><w:tc>{_p('inner1')}</w:tc><w:tc>{_p('inner2')}</w:tc></w:tr></w:tbl>"
    body = (
        "<w:p><w:r><w:t>Anchor</w:t></w:r><w:r><w:pict><v:shape><v:textbox><w:txbxContent>"
        + _p("vmlboxword")
        + "</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>"
        + f"<w:tbl><w:tr><w:tc>{_p('outer')}{nested}</w:tc></w:tr></w:tbl>"
    )
    f = tmp_path / "boxes.docx"
    _write_docx(f, body)

    assert extract_text(str(f), "docx", parsers) == (
        "Anchor\n\nvmlboxword\n\nouter\ninner1 | inner2"
    )


def test_table_row_inside_a_content_control_keeps_its_place(
    tmp_path: Path, parsers: ParsersConfig
) -> None:
    """A repeating-section content control wraps whole rows; python-docx's grid skips them."""
    body = (
        "<w:tbl>"
        f"<w:tr><w:tc>{_p('Item')}</w:tc><w:tc>{_p('Price')}</w:tc></w:tr>"
        "<w:sdt><w:sdtContent>"
        f"<w:tr><w:tc>{_p('Example grain B')}</w:tc><w:tc>{_p('254')}</w:tc></w:tr>"
        "</w:sdtContent></w:sdt>"
        f"<w:tr><w:tc>{_p('Total')}</w:tc><w:tc>{_p('254')}</w:tc></w:tr>"
        "</w:tbl>"
    )
    f = tmp_path / "repeating.docx"
    _write_docx(f, body)

    assert extract_text(str(f), "docx", parsers) == (
        "Item | Price\nExample grain B | 254\nTotal | 254"
    )


def test_text_only_in_a_header_makes_the_document_readable(
    tmp_path: Path, parsers: ParsersConfig
) -> None:
    """Before #354 a document whose words sat only in a header had no extractable text."""
    body = '<w:p/><w:sectPr><w:headerReference w:type="default" r:id="rIdH1"/></w:sectPr>'
    f = tmp_path / "letterhead.docx"
    _write_docx(f, body, {"rIdH1": ("header1", _p("Example Company letterhead"))})

    assert extract_text(str(f), "docx", parsers) == "Example Company letterhead"
