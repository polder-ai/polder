"""FastAPI application of the fusion service.

Exposes ``POST /synthesize`` and its streaming variant ``POST /synthesize/stream``, which fuse
the snippets retrieved by the agents into one answer with validated ``[id]`` citations, using
an OpenAI-compatible inference server. The service binds to loopback only (see
:mod:`polder_fusion.config`); run it with the ``polder-fusion`` command. ``POST /rewrite``
turns a follow-up question into a standalone search query for the gateway (#433, see
:mod:`polder_fusion.rewrite`).

The prompt is kept within ``context_budget_tokens`` by an estimate (see
:mod:`polder_fusion.prompt`). No snippet is cut below ``min_token_budget_per_source``: when the
budget cannot give every snippet that much, the lowest-ranked ones are left out and named in
``droppedSnippetIds`` (#381). When the inference server still refuses the prompt as larger than
its context, the snippets are cut further (or more are left out) and the request is sent again,
at most ``_CONTEXT_RETRIES`` times (#318). A model that gives no answer is an error, never an empty
answer: ``/synthesize`` answers 502 with a ``FusionErrorCode`` and fixed text,
``/synthesize/stream`` an ``error`` event with the same. The inference server's finish reason
is logged and sent as ``finishReason`` (#447): ``length`` marks an answer cut off at
``max_tokens``, which the gateway then says under it.

At most ``answer_limit`` requests use the model at once and a bounded number wait (#300, #529, see
:mod:`polder_fusion.queue`); any other gets a 429 with ``Retry-After``, or an ``error`` event with
code ``busy`` once its stream has started. Every request has a deadline that covers the wait and
the answer (:class:`_Budget`), and one whose client left gives up its place, waiting or not.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from polder_fusion import __version__
from polder_fusion import citations as citations_mod
from polder_fusion import llm as llm_mod
from polder_fusion import prompt as prompt_mod
from polder_fusion import queue as queue_mod
from polder_fusion import rewrite as rewrite_mod
from polder_fusion.config import (
    AssistantSettings,
    FusionSettings,
    answer_limit,
    get_assistant_settings,
    get_settings,
    log_profile_overrides,
)
from polder_fusion.decline import is_pure_decline
from polder_fusion.entities import escaped_entities
from polder_fusion.llm import FinishReason
from polder_fusion.schema import (
    Citation,
    FusionErrorCode,
    FusionRequest,
    FusionResponse,
    FusionStreamChunk,
    RewriteRequest,
    RewriteResponse,
    Snippet,
)
from polder_sdk.inference_client import AsyncInferenceClient, InferenceError
from polder_sdk.locale import DEFAULT_LANGUAGE

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    """Health-check payload."""

    status: str
    service: str
    modelLoaded: bool
    # The sampling settings the service answers with (``fusion.seed``, ``fusion.temperature``),
    # so an evaluation run can record what the service used (#448). ``seed`` is None when unset.
    seed: int | None = None
    temperature: float | None = None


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

    try:
        ready = await _probe_inference(client)
    except asyncio.CancelledError:  # the time limit of /healthz
        await _aclose_quietly(client)
        raise
    if ready:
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
    log_profile_overrides(settings)
    state.settings = settings
    state.assistant = get_assistant_settings()
    state.model = None
    state.model_load_error = None
    # A fresh gate, bound to this event loop by the first request.
    queue_mod.configure(answer_limit(settings), settings.max_queued_answers)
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

#: How long after its deadline a stream may still be sending, before it is cut off.
_SEND_GRACE_S = 5.0

#: Longest wait of ``/healthz`` for the inference server. Below the 2 s the gateway waits for it.
_HEALTH_TIMEOUT_S = 1.0

# Time-gate the disconnect poll so a stream does not pay a syscall per token. 50 ms keeps
# cancellation responsive while smoothing variable token rates. /synthesize polls as often.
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


#: Retries after the inference server refused a prompt as larger than its context.
_CONTEXT_RETRIES = 2
#: Share of the context a retry aims for: the server's count is exact, the snippet cut is not.
_CONTEXT_FILL = 0.9

#: The text a user may see for each FusionErrorCode; never the inference server's reply.
_FAILURE_MESSAGES: dict[FusionErrorCode, str] = {
    "context_overflow": "The question draws on more text than the answer model can read at once.",
    "inference_failed": "The answer model could not answer this question.",
    "inference_unavailable": "The answer model is not reachable.",
    "busy": "The answer model is busy with other questions.",
}
_UNEXPECTED_FAILURE_MESSAGE = "The fusion service could not answer this question."
#: The code of a reply that holds no answer text (empty, whitespace, or only invalid citations).
_EMPTY_REASON: FusionErrorCode = "inference_failed"


class _DeadlineExceeded(Exception):
    """The request used up its time (see :class:`_Budget`) before the answer was complete."""


@dataclass(frozen=True)
class _Budget:
    """The time one request may take, fixed when it arrives (#300)."""

    #: When the answer must be complete, on the event loop's clock.
    expires_at: float
    #: Longest wait for a place at the model: at most half of the time, so that an answer that
    #: gets its turn late still has as much time to be written as it waited.
    wait_s: float


def _budget(request: FusionRequest, settings: FusionSettings) -> _Budget:
    """``request_deadline_s``, or the request's ``timeoutMs`` when that is shorter."""
    total_ms = settings.request_deadline_s * 1000
    if request.timeoutMs is not None:
        total_ms = min(total_ms, request.timeoutMs)
    total_s = total_ms / 1000
    return _Budget(
        expires_at=asyncio.get_running_loop().time() + total_s,
        wait_s=min(settings.queue_timeout_s, total_s / 2),
    )


async def _next_token(tokens: AsyncGenerator[str, None], expires_at: float) -> str | None:
    """The stream's next token, None at its end; :class:`_DeadlineExceeded` at ``expires_at``.

    The timeout covers this one step, never a ``yield`` of the endpoint's own generator: a timeout
    cancels the task that entered it, and between two steps of a generator that task is doing
    something else. The check up front covers tokens that are ready without a wait.
    """
    if asyncio.get_running_loop().time() >= expires_at:
        raise _DeadlineExceeded
    try:
        async with asyncio.timeout_at(expires_at):
            return await anext(tokens)
    except StopAsyncIteration:
        return None
    except TimeoutError as exc:
        raise _DeadlineExceeded from exc


def _log_busy(exc: queue_mod.GateBusyError, request_id: str, endpoint: str) -> None:
    logger.warning(
        "synthesize_busy",
        extra={
            "request_id": request_id,
            "endpoint": endpoint,
            "reason": exc.reason,
            "retry_after_s": exc.retry_after_s,
        },
    )


def _busy_response(exc: queue_mod.GateBusyError, request_id: str, endpoint: str) -> HTTPException:
    """The 429 for a request without a place, with ``Retry-After`` and the ``busy`` code."""
    _log_busy(exc, request_id, endpoint)
    return HTTPException(
        status_code=429,
        detail={
            "code": "busy",
            "message": _FAILURE_MESSAGES["busy"],
            "retryAfterS": exc.retry_after_s,
        },
        headers={"Retry-After": str(exc.retry_after_s)},
    )


class _ClientGone(Exception):
    """The client closed the connection before its answer was ready."""


async def _wait_for_disconnect(http_request: Request) -> None:
    while not await http_request.is_disconnected():
        await asyncio.sleep(_DISCONNECT_POLL_INTERVAL_S)


async def _while_connected[T](http_request: Request, work: Coroutine[Any, Any, T]) -> T:
    """The result of ``work``, or :class:`_ClientGone` when the client leaves first.

    A plain (not streaming) handler runs on after its client left, and would keep its place in the
    queue or at the model. ``work`` is then cancelled, and has ended (its place is free, its
    upstream connection closed) when this returns; the same when this task itself is cancelled.
    """
    task = asyncio.create_task(work)
    watcher = asyncio.create_task(_wait_for_disconnect(http_request))
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        watcher.result()  # Raises when the watcher failed: that says nothing about the client.
        raise _ClientGone
    finally:
        watcher.cancel()
        task.cancel()
        await asyncio.gather(watcher, task, return_exceptions=True)


class _EventStreamResponse(StreamingResponse):
    """A server-sent event stream that closes its generator when the response ends.

    Starlette stops reading the generator when the client leaves. When that happens while a frame
    is being sent, the generator is left suspended at its ``yield`` until it is garbage-collected,
    and would keep its place at the model all that time.

    A client that stays connected but stops reading suspends it there too, once the buffers are
    full, and the deadline inside the generator is then never looked at. So the whole response
    ends ``_SEND_GRACE_S`` after ``expires_at``, which leaves time for the generator's last event.
    """

    def __init__(self, events: AsyncGenerator[str, None], expires_at: float) -> None:
        super().__init__(events, media_type="text/event-stream")
        self._events = events
        self._ends_at = expires_at + _SEND_GRACE_S

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with asyncio.timeout_at(self._ends_at):
                await super().__call__(scope, receive, send)
        except TimeoutError:
            # Returning without the end of the response makes the server close the connection.
            logger.warning("synthesize_stream_client_stalled")
        finally:
            await self._events.aclose()


@dataclass(frozen=True)
class _Rendered:
    """A rendered request with the token estimates a retry after an overflow needs."""

    content: str | list[dict[str, str]]
    #: Estimate of everything except the snippet texts (system prompt, envelopes, question, ...).
    fixed_tokens: int
    #: Estimate of the snippet texts as they were cut.
    snippet_tokens: int
    #: The snippets in the prompt: the request's, best first, without the dropped ones (#381).
    kept: list[Snippet]
    #: Ids of the request's snippets left out of the prompt, in request order (#381).
    dropped: list[str]


def _render(
    request: FusionRequest,
    settings: FusionSettings,
    snippet_tokens: int | None = None,
    candidates: list[Snippet] | None = None,
) -> _Rendered:
    """Render the request for ``settings.inference_mode``.

    ``chat`` yields system and user messages, ``completion`` the single raw prompt; both carry
    the same content (see ``prompt._context_parts``). The prompt introduces the assistant by the
    request's persona, else by the configured ``assistant.name``, in the request's language, else
    the configured one.

    The snippets share ``snippet_tokens``, by default what ``context_budget_tokens`` leaves after
    everything else the model reads: the system prompt, the snippet envelopes, the previous
    answer, and the question (#318). They keep at least half of the budget, so a long previous
    answer cannot starve the evidence.

    Of ``candidates`` (default: the request's snippets; a retry passes the ones the previous
    render kept), only as many are kept as can each get ``min_token_budget_per_source`` tokens
    (at most ``token_budget_per_source``); the rest, at the end of the list, are left out (#381).
    The gateway sends the snippets best first, so those are the lowest-ranked. One snippet is
    always kept.
    """

    language = _language(request, settings)
    assistant_name = _assistant_name(request)
    snippets = request.snippets if candidates is None else candidates
    per_source = settings.token_budget_per_source
    floor = min(settings.min_token_budget_per_source, per_source)
    fixed_by_count: dict[int, int] = {}

    def fixed_of(count: int) -> int:
        if count not in fixed_by_count:
            fixed_by_count[count] = prompt_mod.fixed_prompt_tokens(
                request.question, snippets[:count], request.threadSummary, language, assistant_name
            )
        return fixed_by_count[count]

    def allowance(count: int) -> int:
        if snippet_tokens is not None:
            return snippet_tokens
        budget = settings.context_budget_tokens
        markers = count * prompt_mod.cut_marker_tokens()
        return max(budget // 2, budget - fixed_of(count) - markers)

    kept_count = prompt_mod.kept_snippet_count(
        len(snippets),
        lambda count: prompt_mod.per_source_budget(count, per_source, allowance(count)),
        floor,
    )
    kept = snippets[:kept_count]
    fixed = fixed_of(kept_count)
    kwargs: dict[str, Any] = {
        "question": request.question,
        "snippets": kept,
        "thread_summary": request.threadSummary,
        "token_budget_per_source": prompt_mod.per_source_budget(
            kept_count, per_source, allowance(kept_count)
        ),
        "language": language,
        "assistant_name": assistant_name,
    }
    content: str | list[dict[str, str]]
    if settings.inference_mode == "chat":
        content = prompt_mod.build_messages(**kwargs)
    else:
        content = prompt_mod.build_prompt(**kwargs)
    used = max(0, prompt_mod.estimate_prompt_tokens(content) - fixed)
    # ``kept`` is a prefix of the request's snippets (a retry's candidates are one too).
    dropped = [snippet.id for snippet in request.snippets[kept_count:]]
    return _Rendered(
        content=content, fixed_tokens=fixed, snippet_tokens=used, kept=kept, dropped=dropped
    )


def _smaller_snippet_tokens(
    rendered: _Rendered, overflow: llm_mod.ContextOverflow, max_tokens: int
) -> int | None:
    """The snippet allowance for a retry after ``overflow``, or None when cutting cannot help.

    With the server's counts the snippets are scaled to fit ``_CONTEXT_FILL`` of the context
    minus room for the answer (``max_tokens``, at most half the context); when the rest of the
    prompt alone does not fit that room, cutting snippets cannot help. Without counts, or with
    counts that give no usable size, the snippets are halved. Each retry cuts at least a quarter.
    """
    current = rendered.snippet_tokens
    if current <= 1:
        return None
    smaller = 0
    prompt, context = overflow.prompt_tokens, overflow.context_tokens
    if prompt and context:
        room = int(max(context - max_tokens, context // 2) * _CONTEXT_FILL)
        target = room - rendered.fixed_tokens
        if target <= 0:
            return None
        actual = prompt - rendered.fixed_tokens
        if actual > 0:
            smaller = target * current // actual
    if smaller < 1:
        smaller = current // 2
    return min(smaller, current * 3 // 4)


def _retry_render(
    exc: InferenceError,
    rendered: _Rendered,
    request: FusionRequest,
    settings: FusionSettings,
    request_id: str,
    attempt: int,
) -> _Rendered | None:
    """The request rendered with less snippet text after a context overflow, else None.

    None when ``exc`` is not an overflow, the retries are used up, or the snippets cannot shrink.
    """
    overflow = llm_mod.context_overflow(exc)
    if overflow is None or attempt >= _CONTEXT_RETRIES:
        return None
    snippet_tokens = _smaller_snippet_tokens(rendered, overflow, settings.max_tokens)
    if snippet_tokens is None:
        return None
    logger.warning(
        "synthesize_context_overflow_retry",
        extra={
            "request_id": request_id,
            "attempt": attempt + 1,
            "prompt_tokens": overflow.prompt_tokens,
            "context_tokens": overflow.context_tokens,
            "snippet_tokens": snippet_tokens,
        },
    )
    return _render(request, settings, snippet_tokens, rendered.kept)


def _failure(exc: Exception, request_id: str, event: str) -> tuple[FusionErrorCode | None, str]:
    """The error code and fixed text for ``exc``; logs it without the server's reply.

    The code is None for an error that is not the model's (a bug); that one is logged with its
    traceback.
    """
    code: FusionErrorCode
    if isinstance(exc, InferenceError):
        code = "context_overflow" if llm_mod.context_overflow(exc) else "inference_failed"
    elif isinstance(exc, httpx.ReadTimeout | _DeadlineExceeded):
        code = "inference_failed"
    elif isinstance(exc, httpx.TransportError):
        code = "inference_unavailable"
    else:
        logger.exception(event, extra={"request_id": request_id})
        return None, _UNEXPECTED_FAILURE_MESSAGE
    logger.error(
        event,
        extra={
            "request_id": request_id,
            "reason": code,
            "error_type": type(exc).__name__,
            "status": getattr(exc, "status", None),
        },
    )
    return code, _FAILURE_MESSAGES[code]


async def _complete(
    client: AsyncInferenceClient,
    content: str | list[dict[str, str]],
    settings: FusionSettings,
    finish: llm_mod.FinishRecorder,
) -> str:
    """One non-streaming completion over the transport ``content`` was rendered for.

    ``finish`` receives the server's finish reason (#447).
    """
    if isinstance(content, list):
        return await llm_mod.generate_chat(
            client,
            content,
            max_tokens=settings.max_tokens,
            stop=_STOP,
            temperature=settings.temperature,
            seed=settings.seed,
            on_finish=finish,
        )
    return await llm_mod.generate(
        client,
        content,
        max_tokens=settings.max_tokens,
        stop=_STOP,
        temperature=settings.temperature,
        seed=settings.seed,
        on_finish=finish,
    )


def _open_stream(
    client: AsyncInferenceClient,
    content: str | list[dict[str, str]],
    settings: FusionSettings,
    cancel_event: asyncio.Event,
    finish: llm_mod.FinishRecorder,
) -> AsyncGenerator[str, None]:
    """One streaming completion over the transport ``content`` was rendered for.

    ``finish`` receives the server's finish reason (#447), from the stream's last chunk.
    """
    if isinstance(content, list):
        return llm_mod.generate_chat_stream(
            client,
            content,
            max_tokens=settings.max_tokens,
            stop=_STOP,
            temperature=settings.temperature,
            seed=settings.seed,
            cancel_event=cancel_event,
            on_finish=finish,
        )
    return llm_mod.generate_stream(
        client,
        content,
        max_tokens=settings.max_tokens,
        stop=_STOP,
        temperature=settings.temperature,
        seed=settings.seed,
        cancel_event=cancel_event,
        on_finish=finish,
    )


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
    skip: bool = False,
) -> str | None:
    """The abstain answer in ``language`` when the relevance gate fires, else None (ask the model).

    Fires only when ``min_rerank_score`` is set and the request carries rerank scores whose best
    is below it. With ``skip`` (an inventory question, #455) it never fires: where it would have,
    it logs ``synthesize_relevance_gate_skipped`` and the model is asked. Logs the scores only,
    never snippet text or the question.
    """
    threshold = settings.min_rerank_score
    if threshold is None or best_score is None or best_score >= threshold:
        return None
    if skip:
        logger.info(
            "synthesize_relevance_gate_skipped",
            extra={
                "request_id": request_id,
                "endpoint": endpoint,
                "best_rerank_score": best_score,
                "min_rerank_score": threshold,
            },
        )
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


def _is_abstain(answer: str, language: str) -> bool:
    """Whether ``answer`` is the catalog's abstain answer (this request's language, or English).

    The model is not asked for it, but may still write it. It is a decline whatever the question.
    """
    folded = prompt_mod.fold_answer(answer)
    return any(
        folded == prompt_mod.fold_answer(prompt_mod.abstain_phrase(lang))
        for lang in (language, DEFAULT_LANGUAGE)
    )


def _is_decline(
    answer: str,
    citations: list[Citation],
    question: str,
    language: str,
    finish_reason: FinishReason | None,
) -> bool:
    """Whether ``answer`` says only that the sources do not hold what was asked.

    That is the catalog's abstain answer, or a decline in the model's own words (see
    :mod:`polder_fusion.decline`). An answer that was cut off might have gone on to state something.
    """
    if citations:
        return False
    if _is_abstain(answer, language):
        return True
    return finish_reason != "length" and is_pure_decline(answer, question)


def _trim_start(text: str) -> str:
    """``text`` without the whitespace before it, except the indentation of a code fence.

    Without it, the closing fence would stand too far to the right to close the block, and the rest
    of the answer would count as code. The fence arrives in one piece: see
    :class:`polder_fusion.code_blocks.CodeSplitter`.
    """
    trimmed = text.lstrip()
    if not trimmed.startswith(("```", "~~~")):
        return trimmed
    return text[text.rfind("\n", 0, len(text) - len(trimmed)) + 1 :]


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
    folded = prompt_mod.fold_answer(text)
    name = prompt_mod.fold_answer(assistant_name)
    if not name:
        return False
    name_pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    if not name_pattern.search(folded):
        return False
    body = name_pattern.sub(" ", folded).rstrip(" .!?")
    return _SENTENCE_END.search(body) is None


def _is_uncited(
    answer: str, citations: list[Citation], declined: bool, assistant_name: str
) -> bool:
    """Whether a model answer kept no valid citation after all repairs.

    False for an empty answer, for a decline (see :func:`_is_decline`), and for a short identity
    answer (see :func:`_is_identity_answer`): none of them claims anything a source should back.
    """
    if citations or declined or not answer.strip():
        return False
    return not _is_identity_answer(answer, assistant_name)


def _unavailable_reason() -> str:
    settings = state.settings or get_settings()
    return state.model_load_error or _unreachable_message(settings)


async def _model_ready() -> bool:
    """Whether the inference server is ready now, asked at the moment of the call.

    ``state.model`` alone does not say: it is set by the first probe that succeeds and stays set
    when the server stops later, and it stays None until a question comes when the server was late.
    Not asked while an answer is being written: the model is there, and a server that does one
    thing at a time would not answer. The client is kept when the server is gone, because a
    request may still use it; the next question reports its own failure.
    """
    client = state.model
    if client is not None and queue_mod.get_gate().in_use:
        return True
    try:
        async with asyncio.timeout(_HEALTH_TIMEOUT_S):
            if client is None:
                return await _ensure_inference_available() is not None
            return await _probe_inference(client)
    except TimeoutError:
        return False


@app.get("/healthz", response_model=HealthResponse)
async def healthz() -> HealthResponse:
    """Liveness (it answers), and readiness: whether the inference server is ready now."""
    logger.info("healthz_called")
    ready = await _model_ready()
    # Only what the running service loaded: a health probe never reads the configuration again.
    settings = state.settings
    return HealthResponse(
        status="ok" if ready else "degraded",
        service="polder-fusion",
        modelLoaded=ready,
        seed=None if settings is None else settings.seed,
        temperature=None if settings is None else settings.temperature,
    )


@dataclass(frozen=True)
class _Completed:
    """The model's whole reply, and the prompt it read (smaller after an overflow retry)."""

    text: str
    rendered: _Rendered
    finish_reason: FinishReason | None
    waited_s: float


async def _complete_in_turn(
    client: AsyncInferenceClient,
    rendered: _Rendered,
    request: FusionRequest,
    settings: FusionSettings,
    request_id: str,
    budget: _Budget,
) -> _Completed:
    """Wait for a place at the model and get its whole reply, within ``budget``.

    Raises ``GateBusyError`` without a place, and the ``HTTPException`` of the endpoint when the
    model gave no reply. The retries after a context overflow keep the place and the deadline.
    """
    async with queue_mod.get_gate().slot(budget.wait_s) as waited_s:
        attempt = 0
        while True:
            finish = llm_mod.FinishRecorder()
            try:
                async with asyncio.timeout_at(budget.expires_at):
                    text = await _complete(client, rendered.content, settings, finish)
                return _Completed(text, rendered, finish.reason, waited_s)
            except InferenceError as exc:
                smaller = _retry_render(exc, rendered, request, settings, request_id, attempt)
                if smaller is None:
                    code, message = _failure(exc, request_id, "synthesize_inference_failed")
                    # Not an empty 200 either: the gateway would store that as the answer.
                    raise HTTPException(
                        status_code=502, detail={"code": code, "message": message}
                    ) from exc
                rendered, attempt = smaller, attempt + 1
            except (httpx.ReadTimeout, TimeoutError) as exc:
                reason = _DeadlineExceeded() if isinstance(exc, TimeoutError) else exc
                code, message = _failure(reason, request_id, "synthesize_inference_failed")
                raise HTTPException(
                    status_code=502, detail={"code": code, "message": message}
                ) from exc
            except httpx.TransportError as exc:
                # The inference server went away after startup. Answer as for a server that was
                # never reachable: a 503 the gateway reports, not an empty 200 it would store as
                # the assistant's answer.
                logger.error(
                    "synthesize_inference_unreachable",
                    extra={"request_id": request_id, "error_type": type(exc).__name__},
                )
                raise HTTPException(status_code=503, detail=_unreachable_message(settings)) from exc


@app.post("/synthesize", response_model=FusionResponse)
async def synthesize(request: FusionRequest, http_request: Request) -> FusionResponse:
    """Fuse snippets into a cited answer using the inference server.

    Returns 503 when the inference server is unreachable, 429 with ``Retry-After`` when the model
    is busy (see :mod:`polder_fusion.queue`), and 502 when it gave no answer, in time or at all.
    A client that leaves gives up its place. When the relevance gate fires (see
    ``min_rerank_score``), returns the abstain answer without asking the model. ``declined`` marks
    an answer that only says that the sources do not hold what was asked; ``uncited`` any other
    non-empty answer that kept no valid citation after all repairs.
    """
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    language = _language(request, settings)
    budget = _budget(request, settings)

    best_score = _best_rerank_score(request.snippets)
    abstain = _gated_answer(
        settings, best_score, request_id, "synthesize", language, skip=request.inventory
    )
    if abstain is not None:
        return FusionResponse(
            answer=abstain, citations=[], invalidCitations=None, uncited=False, declined=True
        )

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
            "inventory": request.inventory,
            "estimated_prompt_tokens": rendered.fixed_tokens + rendered.snippet_tokens,
            "snippets_dropped": len(rendered.dropped),
            "prompt_preview": _preview(rendered.content),
        },
    )

    try:
        done = await _while_connected(
            http_request, _complete_in_turn(client, rendered, request, settings, request_id, budget)
        )
    except queue_mod.GateBusyError as exc:
        raise _busy_response(exc, request_id, "synthesize") from exc
    except _ClientGone as exc:
        logger.info("synthesize_client_disconnected", extra={"request_id": request_id})
        # Nobody reads this; 499 is the usual status for it in access logs.
        raise HTTPException(status_code=499, detail="client closed the request") from exc
    raw_answer, rendered, finish_reason = done.text, done.rendered, done.finish_reason

    # Only the snippets the model read can be cited (#381).
    valid_ids = [s.id for s in rendered.kept]
    repaired = citations_mod.repair_answer(
        raw_answer, rendered.kept, entities=escaped_entities(rendered.content)
    )
    answer = repaired.text
    parsed = citations_mod.parse_citations(answer)
    valid, invalid_ids = citations_mod.validate(parsed, valid_ids)
    cleaned = _trim_start(citations_mod.strip_invalid(answer, invalid_ids)).rstrip()
    if not cleaned:
        # The model replied, but with nothing to show: as much a failure as an error (#318).
        logger.error(
            "synthesize_empty_answer", extra={"request_id": request_id, "reason": _EMPTY_REASON}
        )
        raise HTTPException(
            status_code=502,
            detail={"code": _EMPTY_REASON, "message": _FAILURE_MESSAGES[_EMPTY_REASON]},
        )
    # A removed title slug is reported like a hallucinated id: both named no retrieved snippet.
    reported = invalid_ids + repaired.stripped
    declined = _is_decline(cleaned, valid, request.question, language, finish_reason)
    uncited = _is_uncited(cleaned, valid, declined, _assistant_name(request))

    duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "synthesize_done",
        extra={
            "request_id": request_id,
            "duration_ms": duration_ms,
            "queue_wait_ms": int(done.waited_s * 1000),
            "valid_citations": len(valid),
            "invalid_citations": len(invalid_ids),
            "mapped_slugs": repaired.mapped,
            "stripped_slugs": len(repaired.stripped),
            "uncited": uncited,
            "declined": declined,
            "snippets_dropped": len(rendered.dropped),
            "finish_reason": finish_reason,
        },
    )

    return FusionResponse(
        answer=cleaned,
        citations=valid,
        invalidCitations=reported or None,
        uncited=uncited,
        declined=declined,
        droppedSnippetIds=rendered.dropped or None,
        finishReason=finish_reason,
    )


@app.post("/rewrite", response_model=RewriteResponse)
async def rewrite(request: RewriteRequest, http_request: Request) -> RewriteResponse:
    """Rewrite a follow-up question into a standalone search query (#433).

    One short, schema-constrained chat completion at temperature 0 (see
    :mod:`polder_fusion.rewrite`). The gateway falls back to the question as typed on any answer
    but a 200 with a query, so this endpoint never waits for the model:

    * 503 when the inference server is not reachable, or at once when every place of
      :mod:`polder_fusion.queue` is taken or waited for. A synthesis that arrives during a
      rewrite can wait for it, at most ``timeoutMs``.
    * 504 when the model did not answer within ``timeoutMs``; the call is cancelled.
    * 502 when the inference server answered with an error.
    * 200 with ``query`` None when the reply held no query that could be read.

    Logs carry lengths and codes only, never the question, the turns, or the query.
    """
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    client = state.model
    if client is None:
        logger.info("rewrite_unavailable", extra={"request_id": request_id})
        raise HTTPException(status_code=503, detail="inference server not ready")
    messages = rewrite_mod.build_messages(
        request.question, [(turn.question, turn.answer) for turn in request.turns]
    )
    started = time.monotonic()
    try:
        # Never a wait (timeout 0): without a free place the question is searched as typed.
        async with queue_mod.get_gate().slot(0, answer=False):
            async with asyncio.timeout(request.timeoutMs / 1000):
                text = await client.chat_completion(
                    messages,
                    max_tokens=rewrite_mod.MAX_TOKENS,
                    temperature=0.0,
                    seed=settings.seed,
                    extra_body=rewrite_mod.EXTRA_BODY,
                )
    except queue_mod.GateBusyError as exc:
        logger.info("rewrite_busy", extra={"request_id": request_id})
        raise HTTPException(status_code=503, detail="inference server busy") from exc
    except TimeoutError as exc:
        logger.info(
            "rewrite_timeout",
            extra={"request_id": request_id, "timeout_ms": request.timeoutMs},
        )
        raise HTTPException(status_code=504, detail="rewrite timed out") from exc
    except (InferenceError, httpx.HTTPError) as exc:
        logger.warning(
            "rewrite_failed",
            extra={"request_id": request_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(status_code=502, detail="rewrite failed") from exc

    query = rewrite_mod.parse_query(text)
    logger.info(
        "rewrite_done",
        extra={
            "request_id": request_id,
            "question_len": len(request.question),
            "turns": len(request.turns),
            "query_len": None if query is None else len(query),
            "latency_ms": round((time.monotonic() - started) * 1000),
        },
    )
    return RewriteResponse(query=query)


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

    Shares the places of :mod:`polder_fusion.queue` with the sync endpoint. When the queue is full
    the answer is a 429, as there; once the stream has started, a request that gets no place ends
    with an ``error`` event with code ``busy`` and ``retryAfterS``. Citations are computed once on
    the fully accumulated answer and sent in the terminal ``done`` event. When the client leaves,
    Starlette cancels the stream, also while it waits for a place or for the first token, and a
    periodic ``Request.is_disconnected`` check ends it between tokens. The upstream connection is
    closed while the place is still held, so the inference server stops before the next request
    starts.

    Tokens pass through :class:`polder_fusion.citations.AnswerFilter`, which repairs a
    parenthesized id, and turns a title slug into the citation of the snippet it names or drops
    it, before it reaches the client. It also turns the entities of the prompt's XML escape back
    into their characters in the answer's code (see :mod:`polder_fusion.entities`). Dropped slugs
    are reported in ``invalidCitations``. When the relevance gate fires, the abstain answer is
    sent as one token event and a done event without citations. ``uncited`` and ``declined`` on
    the done event are computed on the streamed text, as on ``/synthesize``; ``declined`` is sent
    only when true.
    """
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    language = _language(request, settings)
    budget = _budget(request, settings)

    best_score = _best_rerank_score(request.snippets)
    abstain = _gated_answer(
        settings, best_score, request_id, "synthesize_stream", language, skip=request.inventory
    )
    if abstain is not None:
        abstain_text = abstain

        async def _abstain_stream() -> AsyncGenerator[str, None]:
            yield _sse_pack(FusionStreamChunk(type="token", text=abstain_text))
            yield _sse_pack(
                FusionStreamChunk(type="done", citations=[], uncited=False, declined=True)
            )

        return _EventStreamResponse(_abstain_stream(), budget.expires_at)

    client = await _ensure_inference_available()
    if client is None:
        msg = _unavailable_reason()
        logger.warning(
            "synthesize_stream_unavailable",
            extra={"request_id": request_id, "reason": msg},
        )

        async def _error_stream() -> AsyncGenerator[str, None]:
            yield _sse_pack(FusionStreamChunk(type="error", message=msg))

        return _EventStreamResponse(_error_stream(), budget.expires_at)

    gate = queue_mod.get_gate()
    if gate.full():
        # Before the stream starts, so the caller gets a real 429. Requests that pass this check
        # together can still find the queue full in the stream: those get the ``busy`` event.
        raise _busy_response(gate.busy("queue_full"), request_id, "synthesize_stream")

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
            "inventory": request.inventory,
            "estimated_prompt_tokens": rendered.fixed_tokens + rendered.snippet_tokens,
            "snippets_dropped": len(rendered.dropped),
        },
    )

    cancel_event = asyncio.Event()

    async def _event_stream() -> AsyncGenerator[str, None]:
        accumulated: list[str] = []
        last_disconnect_check = 0.0
        current = rendered
        attempt = 0
        try:
            async with gate.slot(budget.wait_s) as waited_s:
                while True:
                    # Only the snippets the model reads can be cited (#381). A retry starts
                    # afresh (nothing was sent yet), possibly with fewer snippets.
                    answer_filter = citations_mod.AnswerFilter(
                        current.kept, escaped_entities(current.content)
                    )
                    finish = llm_mod.FinishRecorder()
                    token_iter = _open_stream(
                        client, current.content, settings, cancel_event, finish
                    )
                    received = False
                    try:
                        while (
                            token := await _next_token(token_iter, budget.expires_at)
                        ) is not None:
                            received = True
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
                            if not accumulated:
                                # Nothing before the first visible character: a reply of only
                                # whitespace must not reach the gateway as a started answer.
                                text = _trim_start(text)
                            if text:
                                accumulated.append(text)
                                yield _sse_pack(FusionStreamChunk(type="token", text=text))
                    except InferenceError as exc:
                        # The server refuses an oversized prompt before the first token, so
                        # nothing was sent yet and the smaller prompt starts the answer afresh.
                        smaller = (
                            None
                            if received
                            else _retry_render(exc, current, request, settings, request_id, attempt)
                        )
                        if smaller is None:
                            raise
                        current, attempt = smaller, attempt + 1
                        continue
                    finally:
                        # Close the upstream stream before the place is released: left to the
                        # garbage collector, the next queued request could reach the inference
                        # server while it still generates for a client that left.
                        await token_iter.aclose()
                    break

            if cancel_event.is_set():
                return

            tail = answer_filter.flush()
            if not accumulated:
                tail = _trim_start(tail)
            if not tail and not accumulated:
                # The model replied, but with nothing to show: an error, not an empty answer.
                logger.error(
                    "synthesize_stream_empty_answer",
                    extra={"request_id": request_id, "reason": _EMPTY_REASON},
                )
                yield _sse_pack(
                    FusionStreamChunk(
                        type="error", code=_EMPTY_REASON, message=_FAILURE_MESSAGES[_EMPTY_REASON]
                    )
                )
                return
            if tail:
                accumulated.append(tail)
                yield _sse_pack(FusionStreamChunk(type="token", text=tail))

            answer = "".join(accumulated)
            parsed = citations_mod.parse_citations(answer)
            valid, invalid_ids = citations_mod.validate(parsed, [s.id for s in current.kept])
            stripped = answer_filter.stripped
            reported = invalid_ids + stripped
            # The stream keeps an invented ``[wiki-9]`` in the text; ``/synthesize`` removes it.
            cleaned = citations_mod.strip_invalid(answer, invalid_ids).strip()
            declined = _is_decline(cleaned, valid, request.question, language, finish.reason)
            uncited = _is_uncited(answer, valid, declined, _assistant_name(request))

            duration_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "synthesize_stream_done",
                extra={
                    "request_id": request_id,
                    "duration_ms": duration_ms,
                    "queue_wait_ms": int(waited_s * 1000),
                    "valid_citations": len(valid),
                    "invalid_citations": len(invalid_ids),
                    "mapped_slugs": answer_filter.mapped,
                    "stripped_slugs": len(stripped),
                    "uncited": uncited,
                    "declined": declined,
                    "snippets_dropped": len(current.dropped),
                    "finish_reason": finish.reason,
                },
            )
            yield _sse_pack(
                FusionStreamChunk(
                    type="done",
                    citations=valid,
                    invalidCitations=reported or None,
                    uncited=uncited,
                    declined=declined or None,
                    droppedSnippetIds=current.dropped or None,
                    finishReason=finish.reason,
                )
            )
        except queue_mod.GateBusyError as exc:
            _log_busy(exc, request_id, "synthesize_stream")
            yield _sse_pack(
                FusionStreamChunk(
                    type="error",
                    code="busy",
                    message=_FAILURE_MESSAGES["busy"],
                    retryAfterS=exc.retry_after_s,
                )
            )
        except Exception as exc:  # surface as a terminal SSE error event
            # Fixed text only: the exception may carry the inference server's reply.
            code, message = _failure(exc, request_id, "synthesize_stream_failed")
            yield _sse_pack(FusionStreamChunk(type="error", code=code, message=message))

    return _EventStreamResponse(_event_stream(), budget.expires_at)
