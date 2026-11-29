"""The ``pdf-info`` tool: page count, document information, and text layer of a PDF.

Wraps :mod:`polder_document_tools.extractors.pdf_info`. It is the default tool and the worked
example for new tools: its wire payload is :class:`PdfInfoPayload`, its result fields describe
that payload for the web app, and its texts are in the message catalog under ``tools.pdf-info``.

Options: none.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polder_document_tools.extractors.pdf_info import EXTRACTION_VERSION, run_pdf_info
from polder_document_tools.schema import CamelModel, DocumentToolSpec, ResultFieldSpec
from polder_document_tools.tools import register


class PdfInfoPayload(CamelModel):
    """Tool-specific payload. A value the PDF does not carry is null."""

    title: str | None
    author: str | None
    page_count: int | None
    # ISO 8601; without an offset when the PDF gives no time zone.
    created: str | None
    modified: str | None
    has_text_layer: bool
    # Words in the first ``pages_read`` pages (the maxPages setting caps them).
    word_count: int
    pages_read: int


@dataclass
class _PdfInfoTool:
    metadata: DocumentToolSpec

    def run(self, path: Path, options: dict[str, Any] | None) -> dict[str, Any]:
        result = run_pdf_info(path)
        payload = PdfInfoPayload(**result["payload"])
        return {**result, "payload": payload.model_dump(by_alias=True)}


register(
    _PdfInfoTool(
        metadata=DocumentToolSpec(
            id="pdf-info",
            supported_mime=("application/pdf",),
            kind="deterministic",
            estimated_seconds=3,
            extraction_version=EXTRACTION_VERSION,
            result_fields=(
                ResultFieldSpec("title", "text"),
                ResultFieldSpec("author", "text"),
                ResultFieldSpec("pageCount", "number"),
                ResultFieldSpec("created", "date"),
                ResultFieldSpec("modified", "date"),
                ResultFieldSpec("hasTextLayer", "boolean"),
                ResultFieldSpec("wordCount", "number"),
                ResultFieldSpec("pagesRead", "number"),
            ),
        ),
    )
)
