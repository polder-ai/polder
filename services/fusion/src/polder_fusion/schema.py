"""Pydantic models of the fusion wire contract (``FusionRequest`` and ``FusionResponse``).

The API gateway sends the top hits of every agent as snippets and receives one answer with
validated citations. Field names are camelCase on the wire.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator

from .llm import FinishReason
from .persona import normalize_assistant_name

#: Agent ids are lowercase: a letter, then letters, digits, and hyphens.
AGENT_ID_PATTERN = r"^[a-z][a-z0-9-]*$"

AgentId = Annotated[str, StringConstraints(pattern=AGENT_ID_PATTERN)]

#: Languages a request may ask for: the catalogs in ``locales/`` (a test keeps them equal).
RequestLanguage = Literal["en", "nl"]

#: Why the model gave no answer (#318), on a stream ``error`` event and in the ``detail`` of a
#: 502 from ``/synthesize``: ``context_overflow`` (the prompt does not fit the model's context,
#: even after fusion cut the snippets), ``inference_failed`` (the model answered with an error,
#: took longer than ``inference_timeout_s``, or the request reached its deadline),
#: ``inference_unavailable`` (the inference server went away). ``busy`` (#300) means the model was
#: not asked: too many requests wait, or none of its places came free in time. It comes with
#: ``retryAfterS``, on a stream ``error`` event and in the ``detail`` of a 429. Mirrors
#: ``FusionErrorCode`` in ``@polder-ai/shared-types``.
FusionErrorCode = Literal["context_overflow", "inference_failed", "inference_unavailable", "busy"]


class SnippetImage(BaseModel):
    """Image that belongs to a snippet's source location.

    Passed through only: the fusion model is text-only and the prompt builder never reads this
    field, so a snippet with or without images produces a byte-identical prompt.
    """

    id: str
    url: str
    fileName: str | None = None
    caption: str | None = None
    mime: str | None = None
    sourceUrl: str | None = None
    width: int | None = None
    height: int | None = None


class Snippet(BaseModel):
    """Evidence chunk supplied by one of the agents."""

    id: str
    # Id of the agent that returned the snippet (for example ``filesystem``).
    source: AgentId
    title: str
    url: str
    score: float
    text: str
    metadata: dict[str, str | int | float | None] = Field(default_factory=dict)
    # Absent for text-only snippets. Never consumed by the prompt builder (see SnippetImage).
    images: list[SnippetImage] | None = None


class Citation(BaseModel):
    """Reference from the answer back to a snippet, with character offsets."""

    snippetId: str
    positions: list[int]


class Persona(BaseModel):
    """The assistant persona the system prompt introduces (only the name, never the gender)."""

    name: str

    @field_validator("name")
    @classmethod
    def _name_is_valid(cls, value: str) -> str:
        # The gateway validated it already; fusion does not rely on that (see persona.py).
        return normalize_assistant_name(value)


class FusionRequest(BaseModel):
    """Inbound payload from the API gateway."""

    question: str
    snippets: list[Snippet]
    threadSummary: str | None = None
    # Absent: the configured ``assistant.name`` (see config.AssistantSettings).
    persona: Persona | None = None
    # The language an admin saved in the web app, sent by the gateway only while one is saved.
    # Absent or null: the configured language (see config.FusionSettings.language). A closed
    # set that selects a shipped catalog, never a path or prompt text.
    language: RequestLanguage | None = None
    # True for a question about a project's documents as a whole (#455): the relevance gate then
    # asks the model even below ``min_rerank_score``, because such a question scores low against
    # every chunk. The gateway sets it only for a project question it recognizes as one. Strict:
    # anything but a JSON boolean (a string "true", 1, null) is a 422, never a skipped gate.
    inventory: StrictBool = False
    # How long the caller waits for the answer, in milliseconds, from the moment fusion reads the
    # request (#300). Fusion stops at this or at ``request_deadline_s``, whichever comes first, so
    # the model does not go on for a caller that gave up. Absent: ``request_deadline_s`` only.
    timeoutMs: Annotated[int, Field(ge=1)] | None = None


class FusionResponse(BaseModel):
    """Synthesized answer and validated citations."""

    answer: str
    citations: list[Citation]
    invalidCitations: list[str] | None = None
    # True when the answer is a model answer (not empty, not a decline) that kept no valid citation
    # after all repairs; the web app then warns that it is not linked to a source.
    uncited: bool = False
    # True when the whole answer says only that the sources do not hold what was asked: the abstain
    # answer, or a decline in the model's own words (see polder_fusion.decline). The gateway then
    # adds no note about the documents the answer used.
    declined: bool = False
    # Ids of the snippets left out of the prompt (#381): the lowest-ranked ones, when the context
    # budget could not give every snippet ``min_token_budget_per_source`` tokens. The model never
    # read them, so the answer cannot cite them; the gateway counts the documents the answer used
    # without them. None when every snippet was read (and from a fusion that predates the field).
    droppedSnippetIds: list[str] | None = None
    # Why the model stopped (#447): ``length`` when the answer reached ``fusion.max_tokens`` and is
    # cut off (the gateway then says so under it), ``stop`` when it ended by itself. None when the
    # inference server reported no reason, and on the abstain answer the relevance gate gives.
    finishReason: FinishReason | None = None


class RewriteTurn(BaseModel):
    """One earlier turn of a conversation: the question and (the start of) its answer."""

    question: Annotated[str, StringConstraints(max_length=2000)]
    answer: Annotated[str, StringConstraints(max_length=4000)]


class RewriteRequest(BaseModel):
    """Inbound payload of ``POST /rewrite`` (#433): a follow-up question and the turns before it.

    The gateway sends the last one or two turns, their answers shortened. ``timeoutMs`` bounds the
    model call: the gateway searches the question as typed once it has waited that long.
    """

    question: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    turns: Annotated[list[RewriteTurn], Field(min_length=1, max_length=2)]
    timeoutMs: Annotated[int, Field(ge=100, le=10_000)] = 1000


class RewriteResponse(BaseModel):
    """The standalone search query; None when the model gave none that could be read."""

    query: str | None = None


class FusionStreamChunk(BaseModel):
    """One SSE event emitted by ``POST /synthesize/stream``.

    ``invalid_citations`` is serialized as ``invalidCitations`` (camelCase) on the wire through
    the field alias. ``uncited`` is set on ``done`` only (see ``FusionResponse.uncited``); it is
    None, and so left out of the frame, on the other event types. ``declined`` is set on ``done``
    only, and only when true (see ``FusionResponse.declined``). ``code`` is set on an ``error``
    event that the model caused (see ``FusionErrorCode``); ``message`` is then fixed text, never
    the inference server's reply. ``dropped_snippet_ids`` (``droppedSnippetIds`` on the wire) is
    set on ``done`` only, and only when snippets were left out (see
    ``FusionResponse.droppedSnippetIds``). ``finish_reason`` (``finishReason`` on the wire) is set
    on ``done`` only, when the inference server reported one (see ``FusionResponse.finishReason``).
    ``retry_after_s`` (``retryAfterS`` on the wire) is set on an ``error`` with code ``busy`` only:
    the whole seconds after which trying again makes sense.
    """

    type: Literal["token", "done", "error"]
    text: str | None = None
    citations: list[Citation] | None = None
    invalid_citations: list[str] | None = Field(default=None, alias="invalidCitations")
    uncited: bool | None = None
    declined: bool | None = None
    dropped_snippet_ids: list[str] | None = Field(default=None, alias="droppedSnippetIds")
    finish_reason: FinishReason | None = Field(default=None, alias="finishReason")
    message: str | None = None
    code: FusionErrorCode | None = None
    retry_after_s: int | None = Field(default=None, alias="retryAfterS")

    model_config = ConfigDict(populate_by_name=True)
