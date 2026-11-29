"""Tool registry of the document-tools service.

Tools register themselves at import time with :func:`register`. Only the tools named in the
``enabledTools`` setting are offered: ``GET /tools`` lists them and ``POST /extract`` dispatches to
them by id. The bundled tools are ``pdf-info`` (enabled by default) and ``pdf-origin`` (an
optional example for trade documents).

Tools that import torch, transformers, sentence-transformers, or faiss must set the macOS
fork-safety environment variables (``OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES``, single-threaded
OpenMP and MKL) *before* the heavy import, ideally inside the function that needs them. The
bundled tools are deterministic and import no ML libraries.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any, Protocol

from polder_document_tools.schema import (
    DocumentTool,
    DocumentToolResultColumn,
    DocumentToolResultField,
    DocumentToolResultSpec,
    DocumentToolSpec,
)
from polder_sdk.locale import Catalog


class Tool(Protocol):
    """A registered document tool.

    ``run`` is called in a worker thread. It returns a dict with the keys ``payload`` (a
    JSON-serializable object with the keys of ``metadata.result_fields``), ``best_confidence``,
    ``evidence`` (rows with ``page``, ``confidence``, ``snippet``), and ``extraction_version``.
    """

    metadata: DocumentToolSpec

    def run(self, path: Path, options: dict[str, Any] | None) -> dict[str, Any]: ...


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    """Add a tool to the registry and return it."""
    REGISTRY[tool.metadata.id] = tool
    return tool


def get_tool(tool_id: str, enabled: Collection[str] | None = None) -> Tool | None:
    """Return the tool registered under ``tool_id``, or None.

    With ``enabled``, a registered tool whose id is not in it counts as unknown too.
    """
    if enabled is not None and tool_id not in enabled:
        return None
    return REGISTRY.get(tool_id)


def resolve_enabled(tool_ids: Sequence[str]) -> list[str]:
    """The configured tool ids, in order and without duplicates.

    Raises:
        ValueError: if an id names no registered tool, so a typo fails at startup.
    """
    unknown = sorted({tool_id for tool_id in tool_ids if tool_id not in REGISTRY})
    if unknown:
        raise ValueError(
            f"enabledTools names unknown tools {unknown}; registered tools: {sorted(REGISTRY)}"
        )
    return list(dict.fromkeys(tool_ids))


def describe(spec: DocumentToolSpec, catalog: Catalog) -> DocumentTool:
    """Public metadata of one tool, with texts from ``catalog``.

    Raises:
        polder_sdk.locale.CatalogError: if a text of the tool is missing from the catalog.
    """
    return DocumentTool(
        id=spec.id,
        label=catalog.get(spec.label_key),
        description=catalog.get(spec.description_key),
        supported_mime=list(spec.supported_mime),
        kind=spec.kind,
        estimated_seconds=spec.estimated_seconds,
        extraction_version=spec.extraction_version,
        result=DocumentToolResultSpec(
            fields=[
                DocumentToolResultField(
                    key=field.key,
                    label=catalog.get(spec.field_label_key(field.key)),
                    kind=field.kind,
                    columns=[
                        DocumentToolResultColumn(
                            key=column.key,
                            label=catalog.get(spec.column_label_key(field.key, column.key)),
                            kind=column.kind,
                        )
                        for column in field.columns
                    ]
                    or None,
                )
                for field in spec.result_fields
            ]
        ),
    )


def list_tools(catalog: Catalog, enabled: Sequence[str] | None = None) -> list[DocumentTool]:
    """Public metadata of the registered tools, with texts from ``catalog``.

    Without ``enabled``, every registered tool in registration order; with it, the tools it
    names, in its order (ids that name no registered tool are skipped).

    Raises:
        polder_sdk.locale.CatalogError: if a listed tool lacks a text in the catalog.
    """
    if enabled is None:
        specs = [tool.metadata for tool in REGISTRY.values()]
    else:
        specs = [REGISTRY[tool_id].metadata for tool_id in enabled if tool_id in REGISTRY]
    return [describe(spec, catalog) for spec in specs]


# Import the bundled tools so the registry is populated when this package is imported.
# Add new tools here; the ``enabledTools`` setting decides which of them are offered.
from polder_document_tools.tools import info as _info  # noqa: E402, F401
from polder_document_tools.tools import origin as _origin  # noqa: E402, F401
