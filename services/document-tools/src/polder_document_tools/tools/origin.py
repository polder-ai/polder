"""The ``pdf-origin`` tool: countries of origin and dispatch from a PDF.

An optional example for trade documents (ingredient lists, customs declarations, supplier
specifications): it is registered but not offered unless the ``enabledTools`` setting names it.
Wraps :mod:`polder_document_tools.extractors.pdf_origin`. Its wire payload is
:class:`PdfOriginPayload`; its texts are in the message catalog under ``tools.pdf-origin``.

Options: ``{"ocr": true}`` runs OCR on pages without a text layer (needs the ``ocr`` extra and
the Tesseract binary).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polder_document_tools.extractors.pdf_origin import EXTRACTION_VERSION, run_pdf_origin
from polder_document_tools.schema import CamelModel, DocumentToolSpec, ResultFieldSpec
from polder_document_tools.tools import register


class PdfOriginPayload(CamelModel):
    """Tool-specific payload. Codes are ISO 3166-1 alpha-2; the United Kingdom is ``GB``."""

    origin_countries: list[str]
    dispatch_countries: list[str]


@dataclass
class _PdfOriginTool:
    metadata: DocumentToolSpec

    def run(self, path: Path, options: dict[str, Any] | None) -> dict[str, Any]:
        use_ocr = bool((options or {}).get("ocr", False))
        result = run_pdf_origin(path, use_ocr=use_ocr)
        payload = PdfOriginPayload(**result["payload"])
        return {**result, "payload": payload.model_dump(by_alias=True)}


register(
    _PdfOriginTool(
        metadata=DocumentToolSpec(
            id="pdf-origin",
            supported_mime=("application/pdf",),
            kind="deterministic",
            estimated_seconds=8,
            extraction_version=EXTRACTION_VERSION,
            result_fields=(
                ResultFieldSpec("originCountries", "countries"),
                ResultFieldSpec("dispatchCountries", "countries"),
            ),
        ),
    )
)
