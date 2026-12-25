"""DOCX attachments read in body order, content controls included (issues #354 and #463).

The fixture is a synthetic .docx built in the test: python-docx writes a blank document and the
test replaces its body with raw XML. No Confluence export is read.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from polder_agent_confluence.processor.content_extractor import extract_attachment_text

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _p(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def _write_docx(path: Path, body: str) -> None:
    import docx

    blank = io.BytesIO()
    docx.Document().save(blank)
    with zipfile.ZipFile(blank) as src, zipfile.ZipFile(path, "w") as out:
        for name in src.namelist():
            data = src.read(name)
            if name == "word/document.xml":
                data = f"<w:document {_W}><w:body>{body}</w:body></w:document>".encode()
            out.writestr(name, data)


def test_docx_attachment_keeps_body_order_and_reads_content_controls(tmp_path: Path) -> None:
    body = (
        _p("Price list")
        + "<w:tbl>"
        + f"<w:tr><w:tc>{_p('Item')}</w:tc><w:tc>{_p('Price')}</w:tc></w:tr>"
        + f"<w:tr><w:tc>{_p('Example fruit A')}</w:tc><w:tc>{_p('')}</w:tc></w:tr>"
        + "</w:tbl>"
        + _p("Notes")
        + "<w:sdt><w:sdtContent>"
        + _p("controlword")
        + "</w:sdtContent></w:sdt>"
        + '<w:p><w:ins w:id="1" w:author="A"><w:r><w:t>insertedword</w:t></w:r></w:ins>'
        + '<w:del w:id="2" w:author="A"><w:r><w:delText>deletedword</w:delText></w:r></w:del></w:p>'
    )
    f = tmp_path / "attachment.docx"
    _write_docx(f, body)

    text = extract_attachment_text(f, "application/octet-stream", "attachment.docx")

    assert text == "\n".join(
        [
            "Price list",
            "Item | Price",
            "Example fruit A | ",
            "Notes",
            "controlword",
            "insertedword",
        ]
    )
