"""Unit tests for polder_sdk.docx_text.

python-docx is not an SDK dependency (the agents that read Word files install it), so these tests
skip when it is missing. The documents are built in memory; the agents' own tests cover whole
.docx files with headers, footers, notes, and comments.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

docx = pytest.importorskip("docx")

from docx.oxml import parse_xml  # noqa: E402
from docx.oxml.ns import nsdecls, qn  # noqa: E402

from polder_sdk import docx_text  # noqa: E402


def _append(document, xml: str) -> None:
    """Insert raw body XML before the body's final w:sectPr."""
    document.element.body.insert(len(document.element.body) - 1, parse_xml(xml))


def test_plain_document_reads_as_python_docx_does() -> None:
    """Paragraphs stripped and non-empty, a table as ' | ' rows with empty cells kept."""
    d = docx.Document()
    d.add_paragraph("  Heading  ")
    d.add_paragraph("")
    t = d.add_table(rows=2, cols=3)
    for r, row in enumerate([["Item", "Unit", "Price"], ["Example fruit A", "", "2,40"]]):
        for c, val in enumerate(row):
            t.cell(r, c).text = val
    d.add_paragraph("End.")

    assert docx_text.document_blocks(d) == [
        "Heading",
        "Item | Unit | Price\nExample fruit A |  | 2,40",
        "End.",
    ]


def test_merged_cell_repeats_per_grid_column_as_before() -> None:
    d = docx.Document()
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).merge(t.cell(0, 1)).text = "Wide"
    t.cell(1, 0).text = "a"
    t.cell(1, 1).text = "b"

    assert docx_text.body_blocks(d) == ["Wide | Wide\na | b"]


def test_unreadable_table_falls_back_to_visible_runs_only() -> None:
    """The raw-run fallback for a table python-docx rejects leaves deleted text out."""
    d = docx.Document()
    t = d.add_table(rows=1, cols=2)
    t.cell(0, 0).text = "system"
    t.cell(0, 1).text = "Gateway"
    p = t.cell(0, 1)._tc.p_lst[0]
    tc_pr = t.cell(0, 0)._tc.get_or_add_tcPr()
    tc_pr.append(parse_xml(f'<w:vMerge {nsdecls("w")} w:val="continue"/>'))
    p.append(
        parse_xml(
            f'<w:del {nsdecls("w")} w:id="1" w:author="A"><w:r><w:t>oldword</w:t></w:r></w:del>'
        )
    )

    assert docx_text.table_rows(t._tbl, d) == ["system Gateway"]


def test_breaks_and_tabs_render_like_python_docx() -> None:
    d = docx.Document()
    _append(
        d,
        f"<w:p {nsdecls('w')}><w:r><w:t>a</w:t><w:tab/><w:t>b</w:t><w:br/><w:t>c</w:t>"
        '<w:br w:type="page"/><w:t>d</w:t><w:noBreakHyphen/><w:t>e</w:t></w:r></w:p>',
    )
    expected = d.paragraphs[-1].text

    assert expected == "a\tb\ncd-e"
    assert docx_text.body_blocks(d) == [expected]


def test_part_that_does_not_parse_is_skipped() -> None:
    part = SimpleNamespace(blob=b"<w:footnotes", partname="/word/footnotes.xml")

    assert docx_text._part_root(part) is None


def test_part_with_an_entity_is_not_expanded() -> None:
    """python-docx's parser resolves no entities, so a part cannot pull in a file."""
    blob = (
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/hostname">]>'
        b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:footnote w:id="1"><w:p><w:r><w:t>&e;</w:t></w:r></w:p></w:footnote></w:footnotes>'
    )
    root = docx_text._part_root(SimpleNamespace(blob=blob, partname="/word/footnotes.xml"))

    assert root is not None
    blocks: list[str] = []
    docx_text._blocks(root.find(qn("w:footnote")), None, blocks)
    assert blocks == []


_BOX = "<w:txbxContent><w:p><w:r><w:t>Letterhead</w:t></w:r></w:p></w:txbxContent>"


@pytest.mark.parametrize(
    "xml",
    [
        pytest.param("<w:p><w:r><w:t> </w:t></w:r></w:p>", id="blank"),
        pytest.param(
            "<w:p><w:r><mc:AlternateContent><mc:Choice Requires='wps'><w:drawing>"
            f"{_BOX}</w:drawing></mc:Choice><mc:Fallback><w:pict>{_BOX}</w:pict></mc:Fallback>"
            "</mc:AlternateContent></w:r></w:p>",
            id="drawingml-text-box",
        ),
        pytest.param(f"<w:p><w:r><w:pict>{_BOX}</w:pict></w:r></w:p>", id="vml-text-box"),
        pytest.param(
            "<w:p><w:del w:id='1' w:author='A'><w:r><w:t>old</w:t></w:r></w:del></w:p>",
            id="deletion",
        ),
    ],
)
def test_a_letterhead_or_a_deletion_is_no_body_text(xml: str) -> None:
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "Letterhead"
    mc = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    _append(d, xml.replace("<w:p>", f"<w:p {nsdecls('w')} {mc}>", 1))

    assert docx_text.has_body_text(d) is False


@pytest.mark.parametrize(
    "xml",
    [
        pytest.param("<w:p><w:r><w:t>word</w:t></w:r></w:p>", id="paragraph"),
        pytest.param(
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>word</w:t></w:r></w:p></w:tc></w:tr></w:tbl>",
            id="table",
        ),
        pytest.param(
            "<w:sdt><w:sdtContent><w:p><w:r><w:t>word</w:t></w:r></w:p></w:sdtContent></w:sdt>",
            id="content-control",
        ),
        pytest.param(
            "<w:p><w:ins w:id='1' w:author='A'><w:r><w:t>word</w:t></w:r></w:ins></w:p>",
            id="insertion",
        ),
    ],
)
def test_text_in_the_body_is_body_text(xml: str) -> None:
    d = docx.Document()
    _append(d, xml.replace(">", f" {nsdecls('w')}>", 1))

    assert docx_text.has_body_text(d) is True


def _paragraph(text: str, properties: str = "") -> str:
    return f"<w:p {nsdecls('w')}><w:pPr>{properties}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def _add_style(
    document, style_id: str, name: str, properties: str = "", based_on: str = ""
) -> None:
    base = f'<w:basedOn w:val="{based_on}"/>' if based_on else ""
    document.styles.element.append(
        parse_xml(
            f'<w:style {nsdecls("w")} w:type="paragraph" w:styleId="{style_id}">'
            f'<w:name w:val="{name}"/>{base}<w:pPr>{properties}</w:pPr></w:style>'
        )
    )


def test_headings_become_markdown_lines_only_when_asked() -> None:
    d = docx.Document()
    d.add_heading("Prices", level=1)
    d.add_heading("Grains", level=2)
    d.add_paragraph("Text.")

    assert docx_text.document_blocks(d) == ["Prices", "Grains", "Text."]
    assert docx_text.document_blocks(d, headings=True) == ["# Prices", "## Grains", "Text."]


def test_a_heading_style_is_known_by_its_built_in_name_or_the_style_it_is_based_on() -> None:
    """Dutch Word calls the style "Kop1" and shows "Kop 1", but stores the name "heading 1"."""
    d = docx.Document()
    _add_style(d, "Kop3", "heading 3")
    _add_style(d, "Hoofdstuk", "Hoofdstuk", based_on="Kop3")
    _add_style(d, "Loop", "Loop", based_on="Loop")
    for style in ("Kop3", "Hoofdstuk", "Loop", "NoSuchStyle"):
        _append(d, _paragraph(style, f'<w:pStyle w:val="{style}"/>'))

    assert docx_text.document_blocks(d, headings=True) == [
        "### Kop3",
        "### Hoofdstuk",
        "Loop",
        "NoSuchStyle",
    ]


def test_a_long_chain_of_styles_is_walked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking every style for all the styles below it takes minutes for a file of 100 KB."""
    d = docx.Document()
    before = len(d.styles.element)
    _add_style(d, "s0", "heading 2")
    for n in range(1, 300):
        _add_style(d, f"s{n}", f"s{n}", based_on=f"s{n - 1}")
    _append(d, _paragraph("Last", '<w:pStyle w:val="s299"/>'))
    asked: list[object] = []
    outline_level = docx_text._outline_level
    monkeypatch.setattr(
        docx_text, "_outline_level", lambda p_pr: asked.append(p_pr) or outline_level(p_pr)
    )

    assert docx_text.document_blocks(d, headings=True) == ["## Last"]
    assert len(asked) <= before + 301


@pytest.mark.parametrize("error", [AttributeError, KeyError, ValueError])
def test_a_document_without_readable_styles_keeps_its_text(error: type[Exception]) -> None:
    d = docx.Document()
    d.add_heading("Prices", level=1)
    _append(d, _paragraph("Direct", '<w:outlineLvl w:val="1"/>'))

    class Damaged:
        element, part = d.element, d.part

        @property
        def styles(self) -> None:
            raise error("styles")

    assert docx_text.document_blocks(Damaged(), headings=True) == ["Prices", "## Direct"]


def test_an_outline_level_wins_from_the_style_and_can_say_body_text() -> None:
    d = docx.Document()
    _add_style(d, "TocTitle", "TOC Heading", '<w:outlineLvl w:val="9"/>', based_on="Heading1")
    _append(d, _paragraph("Contents", '<w:pStyle w:val="TocTitle"/>'))
    _append(d, _paragraph("Direct", '<w:outlineLvl w:val="1"/>'))
    _append(d, _paragraph("Body", '<w:pStyle w:val="Heading1"/><w:outlineLvl w:val="9"/>'))
    _append(d, _paragraph("Deep", '<w:outlineLvl w:val="8"/>'))
    _append(d, _paragraph("Odd", '<w:outlineLvl w:val="x"/>'))
    _append(d, _paragraph("Long", f'<w:outlineLvl w:val="{"9" * 5000}"/>'))

    assert docx_text.document_blocks(d, headings=True) == [
        "Contents",
        "## Direct",
        "Body",
        "###### Deep",
        "Odd",
        "Long",
    ]


def test_bold_text_and_headings_in_cells_and_page_headers_stay_text() -> None:
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "Letterhead"
    d.sections[0].header.paragraphs[0].style = d.styles["Heading 1"]
    d.add_paragraph().add_run("BIG").bold = True
    cell = d.add_table(rows=1, cols=1).cell(0, 0)
    cell.paragraphs[0].text = "Cell"
    cell.paragraphs[0].style = d.styles["Heading 2"]

    assert docx_text.document_blocks(d, headings=True) == ["Letterhead", "BIG", "Cell"]


def test_a_heading_with_a_line_break_is_one_line() -> None:
    d = docx.Document()
    d.add_heading("", level=1).add_run("Part\nTwo")

    assert docx_text.document_blocks(d, headings=True) == ["# Part Two"]
