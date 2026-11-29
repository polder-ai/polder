"""Polder document-tools service: deterministic document analyzers behind a tool registry.

A loopback FastAPI service. Tools register themselves in :mod:`polder_document_tools.tools`
and the ``enabledTools`` setting picks the ones on offer. The default is ``pdf-info`` (page count,
document information, and text layer of a PDF); ``pdf-origin`` (countries of origin and dispatch
in trade documents) is an optional example.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("polder-document-tools")
except PackageNotFoundError:  # pragma: no cover - running from a source tree without metadata
    __version__ = "0.0.0"

__all__ = ["__version__"]
