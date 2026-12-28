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
