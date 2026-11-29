"""Pydantic models of the document-tools wire contract.

Response models alias to camelCase so the JSON wire matches the TypeScript contracts of the API
gateway; the Python attribute names stay snake_case inside the service.

Display texts (a tool's label and description, and the labels of its result fields) are not part
of a tool's registration. They live in the message catalog (``locales/<language>/tools.yaml``) and
are resolved per configured language.

Every tool declares what its ``payload`` holds as a list of result fields (a key and a simple
kind), so the web app can render any tool without code of its own for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """Base for all wire models: emit and accept camelCase keys."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

DocumentToolKind = Literal["deterministic", "llm"]

# How the web app renders one value of a tool's payload. Mirrors DOCUMENT_TOOL_FIELD_KINDS in
# packages/shared-types (a test keeps the two in step):
#   text       a string
#   number     a number
#   boolean    true or false
#   date       an ISO 8601 date or date-time string
#   list       a list of strings
#   countries  a list of ISO 3166-1 alpha-2 codes, shown with country names in the UI language
#   table      a list of objects; ``columns`` names the keys to show, each with a cell kind
DocumentToolFieldKind = Literal["text", "number", "boolean", "date", "list", "countries", "table"]
# The kinds a table cell can have.
DocumentToolCellKind = Literal["text", "number", "boolean", "date"]


@dataclass(frozen=True)
class ResultColumnSpec:
    """One column of a ``table`` result field; its label is ``tools.<id>.columns.<field>.<key>``."""

    key: str
    kind: DocumentToolCellKind = "text"


@dataclass(frozen=True)
class ResultFieldSpec:
    """One key of a tool's payload; its label is ``tools.<id>.fields.<key>`` in the catalog."""

    key: str
    kind: DocumentToolFieldKind
    # Only for kind "table".
    columns: tuple[ResultColumnSpec, ...] = ()

    def __post_init__(self) -> None:
        if (self.kind == "table") != bool(self.columns):
            raise ValueError(
                f"result field {self.key!r}: columns are required for, and only for, a table"
            )


@dataclass(frozen=True)
class DocumentToolSpec:
    """Language-neutral registration of one tool.

    The label and description are looked up in the message catalog under
    ``tools.<id>.label`` and ``tools.<id>.description``; the label of each result field under
    ``tools.<id>.fields.<key>``.
    """

    id: str
    supported_mime: tuple[str, ...]
    kind: DocumentToolKind
    estimated_seconds: int
    extraction_version: int
    # What the payload holds, in display order.
    result_fields: tuple[ResultFieldSpec, ...] = ()

    @property
    def label_key(self) -> str:
        return f"tools.{self.id}.label"

    @property
    def description_key(self) -> str:
        return f"tools.{self.id}.description"

    def field_label_key(self, field_key: str) -> str:
        return f"tools.{self.id}.fields.{field_key}"

    def column_label_key(self, field_key: str, column_key: str) -> str:
        return f"tools.{self.id}.columns.{field_key}.{column_key}"


class DocumentToolResultColumn(CamelModel):
    """One column of a ``table`` field, with its label in the configured language."""

    key: str
    label: str
    kind: DocumentToolCellKind


class DocumentToolResultField(CamelModel):
    """One key of the payload, with its label in the configured language."""

    key: str
    label: str
    kind: DocumentToolFieldKind
    # Only for kind "table"; left out of the JSON otherwise.
    columns: list[DocumentToolResultColumn] | None = None


class DocumentToolResultSpec(CamelModel):
    """What a tool's payload holds, so a client can render it without tool-specific code."""

    fields: list[DocumentToolResultField]


class DocumentTool(CamelModel):
    """One registry entry as served by ``GET /tools``; texts are in the configured language."""

    id: str
    label: str
    description: str
    supported_mime: list[str]
    kind: DocumentToolKind
    estimated_seconds: int
    extraction_version: int
    result: DocumentToolResultSpec


class DocumentToolsRegistryResponse(CamelModel):
    tools: list[DocumentTool]


# ---------------------------------------------------------------------------
# Job lifecycle
# ---------------------------------------------------------------------------

DocumentJobStatusKind = Literal["queued", "running", "done", "error"]


class DocumentExtractResponse(CamelModel):
    job_id: str
    tool_id: str
    status: DocumentJobStatusKind
    position: int
    queue_size: int
    message: str


# ---------------------------------------------------------------------------
# Tool results
# ---------------------------------------------------------------------------


class DocumentEvidence(CamelModel):
    page: int
    confidence: float
    snippet: str


class DocumentToolResult(CamelModel):
    """Result of any tool: common fields plus a tool-specific ``payload`` object.

    ``payload`` holds the keys the tool declares in its result fields (see ``GET /tools``).
    """

    tool_id: str
    best_confidence: float
    evidence: list[DocumentEvidence]
    extraction_version: int
    payload: dict[str, Any]


class DocumentJobStatus(CamelModel):
    job_id: str
    tool_id: str
    status: DocumentJobStatusKind
    file_sha256: str
    file_size_bytes: int
    created_at: int
    started_at: int | None
    finished_at: int | None
    queue_seconds: float | None
    run_seconds: float | None
    total_seconds: float
    position: int
    queue_size: int
    is_busy: bool
    result: DocumentToolResult | None
    error: str | None


class HealthResponse(BaseModel):
    """Health-check payload."""

    status: str
    service: str
    version: str
