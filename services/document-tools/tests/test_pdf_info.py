"""Tests for the ``pdf-info`` tool. Every PDF is synthesized here with reportlab."""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

import polder_document_tools.app as tools_app
from polder_document_tools import tools as tools_mod
from polder_document_tools.extractors.pdf_info import (
    MAX_DECLARED_PAGES,
    MAX_TEXT_CHARS,
    declared_page_count,
    info_text,
    pdf_date_to_iso,
    run_pdf_info,
)


def _pdf(
    pages: list[str],
    *,
    title: str | None = None,
    author: str | None = None,
) -> bytes:
    """A PDF with one line of text per page (an empty string draws a box, no text)."""
    buf = io.BytesIO()
    # invariant: reportlab writes the fixed date 2000-01-01T00:00:00Z instead of the clock.
    c = canvas.Canvas(buf, invariant=1)
    if title is not None:
        c.setTitle(title)
    if author is not None:
        c.setAuthor(author)
    for text in pages:
        if text:
            c.drawString(50, 800, text)
        else:
            c.rect(50, 50, 200, 200, fill=1)
        c.showPage()
    c.save()
    return buf.getvalue()


def _run(client: TestClient, data: bytes, timeout: float = 15.0) -> dict[str, Any]:
    response = client.post(
        "/extract",
        files={"file": ("doc.pdf", data, "application/pdf")},
        data={"tool_id": "pdf-info"},
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["jobId"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body: dict[str, Any] = client.get(f"/jobs/{job_id}").json()
        if body["status"] in ("done", "error"):
            return body
        time.sleep(0.02)
    raise AssertionError(f"job did not finish within {timeout}s")


def test_pdf_info_reports_the_facts_of_a_pdf(client):
    data = _pdf(
        ["Quarterly report for the team", "Second page"],
        title="Quarterly report",
        author="Example Author",
    )
    body = _run(client, data)
    assert body["status"] == "done", body
    result = body["result"]
    assert result["toolId"] == "pdf-info"
    assert result["extractionVersion"] == 1
    assert result["bestConfidence"] == 1.0
    assert result["evidence"] == []
    assert result["payload"] == {
        "pageCount": 2,
        "title": "Quarterly report",
        "author": "Example Author",
        "created": "2000-01-01T00:00:00+00:00",
        "modified": "2000-01-01T00:00:00+00:00",
        "hasTextLayer": True,
        "wordCount": 7,
        "pagesRead": 2,
    }


def test_pdf_info_runs_with_the_default_settings(monkeypatch, service_token):
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS")
    with TestClient(tools_app.app, headers={"Authorization": f"Bearer {service_token}"}) as c:
        body = _run(c, _pdf(["Hello"]))
    assert body["status"] == "done", body


def test_a_pdf_without_text_has_no_text_layer(tmp_path: Path):
    path = tmp_path / "scan.pdf"
    # Empty strings: reportlab otherwise writes "untitled" and "anonymous".
    path.write_bytes(_pdf(["", ""], title="", author=""))
    payload = run_pdf_info(path, max_pages=10)["payload"]
    assert payload["has_text_layer"] is False
    assert payload["word_count"] == 0
    assert payload["page_count"] == 2
    # A value the PDF does not carry is null, not an empty string.
    assert payload["title"] is None
    assert payload["author"] is None


def test_words_are_counted_on_the_first_max_pages_only(tmp_path: Path):
    path = tmp_path / "long.pdf"
    path.write_bytes(_pdf(["one two", "three four five", "six"]))
    payload = run_pdf_info(path, max_pages=2)["payload"]
    assert payload["pages_read"] == 2
    assert payload["word_count"] == 5
    # The page count comes from the page tree, not from the pages read.
    assert payload["page_count"] == 3


def test_the_page_cap_comes_from_the_settings(tmp_path: Path, monkeypatch):
    path = tmp_path / "long.pdf"
    path.write_bytes(_pdf(["one", "two", "three"]))
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_MAX_PAGES", "1")
    assert run_pdf_info(path)["payload"]["pages_read"] == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("D:20240102030405Z", "2024-01-02T03:04:05+00:00"),
        ("D:20240102030405+01'00'", "2024-01-02T03:04:05+01:00"),
        ("D:20240102030405-05'30'", "2024-01-02T03:04:05-05:30"),
        ("D:20240102030405+0100", "2024-01-02T03:04:05+01:00"),
        ("D:20240102030405", "2024-01-02T03:04:05"),
        ("D:2024", "2024-01-01T00:00:00"),
        ("20240102", "2024-01-02T00:00:00"),
        ("D:20241302", None),
        ("D:20240102030405+25'00'", None),
        ("yesterday", None),
        ("", None),
        (None, None),
        (20240102, None),
    ],
)
def test_pdf_dates_become_iso_8601(raw, expected):
    assert pdf_date_to_iso(raw) == expected


def test_document_text_is_cleaned_and_cut_to_size():
    assert info_text("  Line one\nline\x00two\t ") == "Line one line two"
    assert info_text("   ") is None
    assert info_text(b"bytes") is None
    assert len(info_text("x" * (MAX_TEXT_CHARS + 50)) or "") == MAX_TEXT_CHARS


def test_format_and_c1_characters_are_removed_from_document_text():
    # Bidi override, zero-width space and a C1 control would reorder or hide text in the card.
    assert info_text("Invoice\u202efdp.exe") == "Invoice fdp.exe"
    assert info_text("A\u200bB\u0085C") == "A B C"


class _FakeDoc:
    def __init__(self, count: object) -> None:
        self.catalog = {"Pages": {"Count": count}}


class _FakePdf:
    def __init__(self, count: object) -> None:
        self.doc = _FakeDoc(count)


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (3, 3),
        (0, 0),
        (-1, None),
        (True, None),
        (MAX_DECLARED_PAGES, MAX_DECLARED_PAGES),
        (MAX_DECLARED_PAGES + 1, None),
        (10**300, None),
    ],
)
def test_an_absurd_declared_page_count_is_unknown(count: object, expected: int | None):
    assert declared_page_count(_FakePdf(count)) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("tool_id", sorted(tools_mod.REGISTRY))
def test_each_tool_returns_the_payload_keys_it_declares(tool_id, tmp_path: Path):
    path = tmp_path / "doc.pdf"
    path.write_bytes(_pdf(["Country of origin: Germany"], title="Title"))
    tool = tools_mod.REGISTRY[tool_id]
    payload = tool.run(path, None)["payload"]
    assert set(payload) == {field.key for field in tool.metadata.result_fields}
