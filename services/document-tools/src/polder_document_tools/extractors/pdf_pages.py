"""Bounded access to the pages of an uploaded PDF, shared by the PDF tools.

``pdf.pages`` (also with ``pdfplumber.open(pages=...)``) walks every page of the tree before it
filters, and ``PDF.close()`` walks it again to close them all, so a PDF that declares a million
pages costs a million page objects. The helpers here stop the walk at ``max_pages``, close each
page once used, and close the file directly instead of through ``PDF.close()``.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

import pdfplumber
from pdfminer.pdfpage import PDFPage
from pdfplumber.pdf import PDF


@contextlib.contextmanager
def open_pdf(pdf_path: Path) -> Iterator[PDF]:
    """The parsed PDF (document catalog and metadata); no page is read yet."""
    with open(pdf_path, "rb") as stream:
        yield pdfplumber.open(stream)


def walk_pages(pdf: PDF, max_pages: int) -> Iterator[pdfplumber.page.Page]:
    """The first ``max_pages`` pages of ``pdf``, in order; the page tree is not walked further."""
    doctop: float = 0
    raw_pages = islice(PDFPage.create_pages(pdf.doc), max_pages)
    for number, raw in enumerate(raw_pages, start=1):
        page = pdfplumber.page.Page(pdf, raw, page_number=number, initial_doctop=doctop)
        doctop += page.height
        try:
            yield page
        finally:
            page.close()


@contextlib.contextmanager
def first_pages(pdf_path: Path, max_pages: int) -> Iterator[Iterator[pdfplumber.page.Page]]:
    """The first ``max_pages`` pages of the PDF at ``pdf_path``, in order."""
    with open_pdf(pdf_path) as pdf:
        yield walk_pages(pdf, max_pages)
