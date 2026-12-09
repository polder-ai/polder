"""FastAPI application of the fusion service.

Exposes ``POST /synthesize`` and its streaming variant ``POST /synthesize/stream``, which fuse
the snippets retrieved by the agents into one answer with validated ``[id]`` citations, using
an OpenAI-compatible inference server. The service binds to loopback only (see
:mod:`polder_fusion.config`); run it with the ``polder-fusion`` command.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from polder_fusion import __version__
from polder_fusion import citations as citations_mod
from polder_fusion import llm as llm_mod
from polder_fusion import prompt as prompt_mod
from polder_fusion import queue as queue_mod
from polder_fusion.config import (
    AssistantSettings,
    FusionSettings,
    get_assistant_settings,
    get_settings,
)
from polder_fusion.schema import (
    Citation,
    FusionRequest,
    FusionResponse,
    FusionStreamChunk,
    Snippet,
)
from polder_sdk.inference_client import AsyncInferenceClient
from polder_sdk.locale import DEFAULT_LANGUAGE

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    """Health-check payload."""

    status: str
    service: str
    modelLoaded: bool


class _AppState:
    """Mutable container for the inference client and the settings."""

    settings: FusionSettings | None = None
    # The configured assistant persona (the top-level ``assistant`` section).
    assistant: AssistantSettings | None = None
    # The inference client once the server answered a health probe; None while unreachable.
    model: AsyncInferenceClient | None = None
    model_load_error: str | None = None
    recovery_lock: asyncio.Lock | None = None


state = _AppState()


def _unreachable_message(settings: FusionSettings) -> str:
    return f"Inference server not reachable at {settings.inference_url}"


async def _aclose_quietly(client: Any) -> None:
    """Close ``client`` and swallow errors: the client is being discarded anyway."""
    aclose = getattr(client, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            await aclose()


async def _probe_inference(client: Any) -> bool:
    """Single best-effort probe; on an exception, record the error and return False."""
    try:
        return bool(await client.health())
    except Exception as exc:
        state.model_load_error = str(exc)
        return False


async def _acquire_inference_client() -> bool:
    """Construct a fresh client, probe it once, and on success expose it as ``state.model``.

    On failure the client is closed and ``state.model`` stays None. Returns whether the client
    is now live.
    """
    settings = state.settings
    if settings is None:
        return False
    try:
        client = llm_mod.load_client(
            settings.inference_url,
            timeout=settings.inference_timeout_s,
            model=settings.inference_model,
        )
    except Exception as exc:  # log and degrade, do not crash
        state.model_load_error = str(exc)
        logger.exception("fusion_client_init_failed")
        return False

    if await _probe_inference(client):
        state.model = client
        state.model_load_error = None
        return True

    await _aclose_quietly(client)
    return False


async def _ensure_inference_available() -> AsyncInferenceClient | None:
    """Return the live inference client, re-probing lazily when there is none.

    Covers a startup probe budget that ran out before the inference server finished loading,
    and an inference server that restarted while this service kept running. Serialized by a
    recovery lock so concurrent requests do not all race to construct a client. Returns None
    while the server stays unreachable.
    """
    if state.model is not None:
        return state.model
    if state.recovery_lock is None:
        # Created lazily so the lock binds to the running event loop. The lifespan also
        # creates it; this branch covers a lifespan that ran on a different loop.
        state.recovery_lock = asyncio.Lock()
    async with state.recovery_lock:
        if state.model is None:
            logger.info("fusion_inference_lazy_reprobe")
            await _acquire_inference_client()
        return state.model


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Construct the inference client at startup and probe it with a bounded retry budget.

    When every service starts at once, the inference server may still be loading its model;
    the probe retries after each delay in ``startup_probe_delays_s``. If the budget runs out,
    ``state.model`` stays None and the handlers fall back to a lazy re-probe per request.
    """
    settings = get_settings()
    state.settings = settings
    state.assistant = get_assistant_settings()
    state.model = None
    state.model_load_error = None
    queue_mod.reset_for_tests()  # bind a fresh lock to this event loop
    state.recovery_lock = asyncio.Lock()

    delays = (0.0, *settings.startup_probe_delays_s)
    attempts = len(delays)
    for attempt, delay in enumerate(delays, start=1):
        if delay > 0:
            await asyncio.sleep(delay)
        if await _acquire_inference_client():
            logger.info(
                "fusion_inference_ready",
                extra={"url": settings.inference_url, "attempt": attempt},
            )
            break
        if attempt < attempts:
            logger.warning(
                "inference_server_probe_retry",
                extra={
                    "url": settings.inference_url,
                    "attempt": attempt,
                    "total_attempts": attempts,
                    "next_delay_s": delays[attempt],
                },
            )
    else:
        state.model_load_error = state.model_load_error or _unreachable_message(settings)
        logger.error(
            "inference_server_unreachable",
            extra={"url": settings.inference_url, "attempts": attempts},
        )

    yield

    if state.model is not None:
        await _aclose_quietly(state.model)
    state.model = None


app = FastAPI(title="Polder fusion service", version=__version__, lifespan=lifespan)

# Harmless under the chat transport (the model never sees an <answer> cue there); required
# under the raw completion transport.
_STOP = ["</answer>"]

# Time-gate the disconnect poll so a stream does not pay a syscall per token. 50 ms keeps
# cancellation responsive while smoothing variable token rates.
_DISCONNECT_POLL_INTERVAL_S = 0.05


def _assistant_name(request: FusionRequest) -> str:
    """The name the prompt introduces: the request's persona, else ``assistant.name``."""
    if request.persona is not None:
        return request.persona.name
    return (state.assistant or get_assistant_settings()).name


def _language(request: FusionRequest, settings: FusionSettings) -> str:
    """This request's language: the one an admin saved (sent by the gateway), else the configured.

    Per request; ``settings`` is never changed, so the next request without one is unaffected.
    """
    return request.language or settings.language


def _render(request: FusionRequest, settings: FusionSettings) -> str | list[dict[str, str]]:
    """Render the request for ``settings.inference_mode``.

    ``chat`` yields system and user messages, ``completion`` the single raw prompt; both carry
    the same content (see ``prompt._context_parts``). The prompt introduces the assistant by the
    request's persona, else by the configured ``assistant.name``, in the request's language, else
    the configured one.
    """
    kwargs: dict[str, Any] = {
        "question": request.question,
        "snippets": request.snippets,
        "thread_summary": request.threadSummary,
        "token_budget_per_source": prompt_mod.per_source_budget(
            len(request.snippets),
            settings.token_budget_per_source,
            # The snippets share what the question and the previous answer leave of the budget,
            # but never less than half of it: a long summary must not starve the evidence.
            max(
                settings.context_budget_tokens // 2,
                settings.context_budget_tokens
                - prompt_mod.estimate_tokens(request.question)
                - prompt_mod.estimate_tokens(request.threadSummary),
            ),
        ),
        "language": _language(request, settings),
        "assistant_name": _assistant_name(request),
    }
    if settings.inference_mode == "chat":
        return prompt_mod.build_messages(**kwargs)
    return prompt_mod.build_prompt(**kwargs)


def _preview(rendered: str | list[dict[str, str]]) -> str:
    """First 200 characters of what the model reads first (the system prompt)."""
    text = rendered[0]["content"] if isinstance(rendered, list) else rendered
    return text[:200]


#: Snippet metadata key that carries the cross-encoder score of the rerank step.
RERANK_SCORE_KEY = "rerankScore"


def _best_rerank_score(snippets: list[Snippet]) -> float | None:
    """Highest finite ``metadata.rerankScore`` among ``snippets``; None when none carries one."""
    scores = [
        float(value)
        for snippet in snippets
        if isinstance(value := snippet.metadata.get(RERANK_SCORE_KEY), int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    ]
    return max(scores, default=None)


def _gated_answer(
    settings: FusionSettings,
    best_score: float | None,
    request_id: str,
    endpoint: str,
    language: str,
) -> str | None:
    """The abstain answer in ``language`` when the relevance gate fires, else None (ask the model).

    Fires only when ``min_rerank_score`` is set and the request carries rerank scores whose best
    is below it. Logs the scores only, never snippet text or the question.
    """
    threshold = settings.min_rerank_score
    if threshold is None or best_score is None or best_score >= threshold:
        return None
    logger.info(
        "synthesize_relevance_gate",
        extra={
            "request_id": request_id,
            "endpoint": endpoint,
            "best_rerank_score": best_score,
            "min_rerank_score": threshold,
        },
    )
    return prompt_mod.abstain_phrase(language)


def _fold(text: str) -> str:
    """``text`` for comparison: whitespace collapsed, emphasis, quotes, and periods trimmed."""
    return " ".join(text.split()).strip(" *_\"'.").casefold()


def _is_abstain(answer: str, language: str) -> bool:
    """Whether ``answer`` is the catalog's abstain answer (this request's language, or English).

    The model is not asked for it, but may still write it; it has nothing to cite, so it is
    never reported as uncited.
    """
    folded = _fold(answer)
    return any(
        folded == _fold(prompt_mod.abstain_phrase(lang)) for lang in (language, DEFAULT_LANGUAGE)
    )


#: Longest answer (stripped) that can count as a short identity answer.
_IDENTITY_ANSWER_MAX_CHARS = 200
#: Sentence terminators for the one-sentence check of an identity answer.
_SENTENCE_END = re.compile(r"[.!?]")


def _is_identity_answer(answer: str, assistant_name: str) -> bool:
    """Whether ``answer`` is the short "my name is ..." answer the prompt allows without citation.

    The system prompt's last paragraph lets the model answer "who are you?" in one sentence with
    its name, without a citation. Narrow on purpose, so a factual answer never escapes the
    ``uncited`` flag: at most ``_IDENTITY_ANSWER_MAX_CHARS`` characters on a single line, the
    effective assistant name as a whole word, and after folding no sentence terminator except at
    the end (the name itself, such as "B.", does not count). "Ik heet Berta." qualifies; "My
    name is Berta. Leave is requested at the desk." does not.
    """
    text = answer.strip()
    if not text or len(text) > _IDENTITY_ANSWER_MAX_CHARS or "\n" in text:
        return False
    folded = _fold(text)
    name = _fold(assistant_name)
    if not name:
        return False
    name_pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    if not name_pattern.search(folded):
        return False
    body = name_pattern.sub(" ", folded).rstrip(" .!?")
    return _SENTENCE_END.search(body) is None


def _is_uncited(answer: str, citations: list[Citation], language: str, assistant_name: str) -> bool:
    """Whether a model answer kept no valid citation after all repairs.

    False for an empty answer, for the abstain answer, and for a short identity answer (see
    :func:`_is_identity_answer`): none of them claims anything a source should back.
    """
    if citations or not answer.strip():
        return False
    if _is_abstain(answer, language):
        return False
    return not _is_identity_answer(answer, assistant_name)


def _unavailable_reason() -> str:
    settings = state.settings or get_settings()
    return state.model_load_error or _unreachable_message(settings)


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    """Liveness and readiness: reports whether the inference server answered its probe."""
    logger.info("healthz_called")
    return HealthResponse(
        status="ok" if state.model is not None else "degraded",
        service="polder-fusion",
        modelLoaded=state.model is not None,
    )


@app.post("/synthesize", response_model=FusionResponse)
async def synthesize(request: FusionRequest, http_request: Request) -> FusionResponse:
    """Fuse snippets into a cited answer using the inference server.

    Returns 503 when the inference server is unreachable. Concurrent requests are serialized
    by an ``asyncio.Lock`` (see :mod:`polder_fusion.queue`). When the relevance gate fires (see
    ``min_rerank_score``), returns the abstain answer without asking the model. ``uncited`` marks
    a non-empty, non-abstain answer that kept no valid citation after all repairs.
    """
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    language = _language(request, settings)

    best_score = _best_rerank_score(request.snippets)
    abstain = _gated_answer(settings, best_score, request_id, "synthesize", language)
    if abstain is not None:
        return FusionResponse(answer=abstain, citations=[], invalidCitations=None, uncited=False)

    client = await _ensure_inference_available()
    if client is None:
        msg = _unavailable_reason()
        logger.warning("synthesize_unavailable", extra={"request_id": request_id, "reason": msg})
        raise HTTPException(status_code=503, detail=msg)

    started = time.monotonic()

    rendered = _render(request, settings)
    logger.info(
        "synthesize_request",
        extra={
            "request_id": request_id,
            "question_len": len(request.question),
            "snippets": len(request.snippets),
            "inference_mode": settings.inference_mode,
            "language": language,
            "best_rerank_score": best_score,
            "prompt_preview": _preview(rendered),
        },
    )

    lock = queue_mod.get_synthesis_lock()
    async with lock:
        # The inference server owns the KV cache; the lock is backpressure that keeps one
        # completion in flight per fusion process.
        try:
            if isinstance(rendered, list):
                raw_answer = await llm_mod.generate_chat(
                    client,
                    rendered,
                    max_tokens=settings.max_tokens,
                    stop=_STOP,
                    temperature=settings.temperature,
                    seed=settings.seed,
                )
            else:
                raw_answer = await llm_mod.generate(
                    client,
                    rendered,
                    max_tokens=settings.max_tokens,
                    stop=_STOP,
                    temperature=settings.temperature,
                    seed=settings.seed,
                )
        except httpx.TransportError as exc:
            # The inference server went away after startup. Answer as for a server that was
            # never reachable: a 503 the gateway reports, not an empty 200 it would store as
            # the assistant's answer.
            logger.error(
                "synthesize_inference_unreachable",
                extra={"request_id": request_id, "error_type": type(exc).__name__},
            )
            raise HTTPException(status_code=503, detail=_unreachable_message(settings)) from exc

    valid_ids = [s.id for s in request.snippets]
    repaired = citations_mod.repair_answer(raw_answer, request.snippets)
    answer = repaired.text
    parsed = citations_mod.parse_citations(answer)
    valid, invalid_ids = citations_mod.validate(parsed, valid_ids)
    cleaned = citations_mod.strip_invalid(answer, invalid_ids).strip()
    # A removed title slug is reported like a hallucinated id: both named no retrieved snippet.
    reported = invalid_ids + repaired.stripped
    uncited = _is_uncited(cleaned, valid, language, _assistant_name(request))

    duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "synthesize_done",
        extra={
            "request_id": request_id,
            "duration_ms": duration_ms,
            "valid_citations": len(valid),
            "invalid_citations": len(invalid_ids),
            "mapped_slugs": repaired.mapped,
            "stripped_slugs": len(repaired.stripped),
            "uncited": uncited,
        },
    )

    return FusionResponse(
        answer=cleaned,
        citations=valid,
        invalidCitations=reported or None,
        uncited=uncited,
    )


def _sse_pack(chunk: FusionStreamChunk) -> str:
    """Serialize a ``FusionStreamChunk`` as a single SSE ``data:`` frame.

    ``by_alias=True`` gives camelCase wire keys (``invalidCitations``). ``exclude_none=True``
    keeps frames small and matches the discriminated TypeScript union (each event type only
    carries its own fields).
    """
    payload = chunk.model_dump_json(by_alias=True, exclude_none=True)
    return f"data: {payload}\n\n"


@app.post("/synthesize/stream")
async def synthesize_stream(request: FusionRequest, http_request: Request) -> StreamingResponse:
    """Streaming variant of ``/synthesize``: emits SSE token, done, and error events.

    Shares the single-flight ``asyncio.Lock`` with the sync endpoint, so two completions never
    run concurrently. Citations are computed once on the fully accumulated answer and sent in
    the terminal ``done`` event. A periodic ``Request.is_disconnected`` check ends the stream
    and closes the upstream connection while the lock is still held, so the inference server
    stops before the next request starts.

    Tokens pass through :class:`polder_fusion.citations.AnswerFilter`, which repairs a
    parenthesized id, and turns a title slug into the citation of the snippet it names or drops
    it, before it reaches the client. Dropped slugs are reported in ``invalidCitations``. When
    the relevance gate fires, the abstain answer is sent as one token event and a done event
    without citations. ``uncited`` on the done event is computed on the streamed text, as on
    ``/synthesize``.
    """
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    language = _language(request, settings)

    best_score = _best_rerank_score(request.snippets)
    abstain = _gated_answer(settings, best_score, request_id, "synthesize_stream", language)
    if abstain is not None:
        abstain_text = abstain

        async def _abstain_stream() -> AsyncIterator[str]:
            yield _sse_pack(FusionStreamChunk(type="token", text=abstain_text))
            yield _sse_pack(FusionStreamChunk(type="done", citations=[], uncited=False))

        return StreamingResponse(_abstain_stream(), media_type="text/event-stream")

    client = await _ensure_inference_available()
    if client is None:
        msg = _unavailable_reason()
        logger.warning(
            "synthesize_stream_unavailable",
            extra={"request_id": request_id, "reason": msg},
        )

        async def _error_stream() -> AsyncIterator[str]:
            yield _sse_pack(FusionStreamChunk(type="error", message=msg))

        return StreamingResponse(_error_stream(), media_type="text/event-stream")

    started = time.monotonic()

    rendered = _render(request, settings)
    logger.info(
        "synthesize_stream_request",
        extra={
            "request_id": request_id,
            "question_len": len(request.question),
            "snippets": len(request.snippets),
            "inference_mode": settings.inference_mode,
            "language": language,
            "best_rerank_score": best_score,
        },
    )

    valid_ids = [s.id for s in request.snippets]
    answer_filter = citations_mod.AnswerFilter(request.snippets)
    cancel_event = asyncio.Event()

    async def _event_stream() -> AsyncIterator[str]:
        lock = queue_mod.get_synthesis_lock()
        accumulated: list[str] = []
        last_disconnect_check = 0.0
        try:
            async with lock:
                if isinstance(rendered, list):
                    token_iter = llm_mod.generate_chat_stream(
                        client,
                        rendered,
                        max_tokens=settings.max_tokens,
                        stop=_STOP,
                        temperature=settings.temperature,
                        seed=settings.seed,
                        cancel_event=cancel_event,
                    )
                else:
                    token_iter = llm_mod.generate_stream(
                        client,
                        rendered,
                        max_tokens=settings.max_tokens,
                        stop=_STOP,
                        temperature=settings.temperature,
                        seed=settings.seed,
                        cancel_event=cancel_event,
                    )
                try:
                    async for token in token_iter:
                        now = time.monotonic()
                        if now - last_disconnect_check >= _DISCONNECT_POLL_INTERVAL_S:
                            last_disconnect_check = now
                            if await http_request.is_disconnected():
                                cancel_event.set()
                                logger.info(
                                    "synthesize_stream_client_disconnected",
                                    extra={"request_id": request_id},
                                )
                                return
                        text = answer_filter.feed(token)
                        if text:
                            accumulated.append(text)
                            yield _sse_pack(FusionStreamChunk(type="token", text=text))
                finally:
                    # Close the upstream stream before the lock is released: left to the
                    # garbage collector, the next queued request could reach the inference
                    # server while it still generates for a client that left.
                    await token_iter.aclose()

            if cancel_event.is_set():
                return

            tail = answer_filter.flush()
            if tail:
                accumulated.append(tail)
                yield _sse_pack(FusionStreamChunk(type="token", text=tail))

            answer = "".join(accumulated)
            parsed = citations_mod.parse_citations(answer)
            valid, invalid_ids = citations_mod.validate(parsed, valid_ids)
            stripped = answer_filter.stripped
            reported = invalid_ids + stripped
            uncited = _is_uncited(answer, valid, language, _assistant_name(request))

            duration_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "synthesize_stream_done",
                extra={
                    "request_id": request_id,
                    "duration_ms": duration_ms,
                    "valid_citations": len(valid),
                    "invalid_citations": len(invalid_ids),
                    "mapped_slugs": answer_filter.mapped,
                    "stripped_slugs": len(stripped),
                    "uncited": uncited,
                },
            )
            yield _sse_pack(
                FusionStreamChunk(
                    type="done",
                    citations=valid,
                    invalidCitations=reported or None,
                    uncited=uncited,
                )
            )
        except Exception as exc:  # surface as a terminal SSE error event
            logger.exception("synthesize_stream_failed", extra={"request_id": request_id})
            yield _sse_pack(FusionStreamChunk(type="error", message=str(exc)))

    return StreamingResponse(_event_stream(), media_type="text/event-stream")
