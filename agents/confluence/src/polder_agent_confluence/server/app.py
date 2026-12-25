"""FastAPI server of the Confluence agent.

An asyncio job queue, and a lock it shares with ``POST /v1/ask``, guarantee the LLM is never
called in parallel. The query encoder is
loaded synchronously at server startup (before the worker loop starts). The HTML UI is built
in, so the server runs standalone without static files.

Endpoints:
    POST /ask               — ask a question, get a job_id back
    GET  /job/{job_id}      — poll the job status and answer
    POST /search            — retrieval only: the source list without an LLM answer
    GET  /status            — server-wide busy status
    GET  /media/{media_id}  — a harvested image from the MediaStore (contract C3)
    GET  /healthz           — liveness: agent id, version, contract, and the spaces with a shard
    GET  /                  — HTML interface (browser)

The agent contract v1 (ADR 0025, docs/contracts/agent-api.openapi.yaml) is served next to the
unversioned routes above, which the gateway still calls: POST /v1/search, POST /v1/ask
(synchronous: ``{answer, sources}``, no job), and GET /v1/media/{media_id}. Each runs the same
logic as its unversioned twin; polder_agent_confluence.server.v1 maps the hits to the v1 shapes.
GET /v1/topics has no twin (polder_agent_confluence.server.topics).

The UI text comes from the message catalog of ``settings.language``. Every value interpolated
into the HTML is escaped, and the page script inserts data (answers, source titles, snippets)
as text only, never as markup. JSON responses and error details are English API text.
"""

import asyncio
import functools
import json
import logging
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from html import escape
from importlib import resources
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from polder_agent_confluence.config import Settings, message_catalog
from polder_agent_confluence.server.v1 import (
    AGENT_ID,
    ASK_TOP_K_MAX,
    CONTRACT,
    SEARCH_TOP_K_MAX,
    AskRequestV1,
    SearchRequestV1,
    agent_version,
    resolve_top_k,
    to_v1_hits,
)
from polder_sdk.locale import Catalog
from polder_sdk.mediastore import VARIANT_MIME, MediaStore, mime_for_extension, parse_variant_width

logger = logging.getLogger("confluence.server")

# Contract C3: media ids are sha256 hex digests; nothing else gets through (fullmatch: a
# trailing newline is not a digit).
MEDIA_ID_RE = re.compile(r"[a-f0-9]{64}")

# Immutable: the bytes are content-addressed, so the content behind a
# media_id never changes by definition.
MEDIA_CACHE_CONTROL = "public, max-age=31536000, immutable"


# ---------------------------------------------------------------------------
# Job model
# ---------------------------------------------------------------------------


@dataclass
class Job:
    id: str
    question: str
    status: str = "queued"  # queued | running | done | error
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    answer: str | None = None
    sources: list | None = None
    error: str | None = None

    @property
    def queue_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        return max(0.0, self.started_at - self.created_at)

    @property
    def run_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    @property
    def total_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.created_at)


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class AskRequest(BaseModel):
    question: str


class SearchRequest(BaseModel):
    query: str
    top_k: int | None = None
    # None = keyword routing, [] = all shards (see rag.search.search).
    space_keys: list[str] | None = None


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(settings: Settings, project_root: Path | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        settings: the agent configuration.
        project_root: directory that relative configuration paths resolve against
            (default: the configuration file's directory, ``settings.base_dir``).
    """
    root = Path(project_root) if project_root is not None else settings.base_dir
    ui_html = render_ui(settings, message_catalog(settings.language))

    # State, per process
    jobs: dict[str, Job] = {}
    pending: deque[str] = deque()
    pending_cv = asyncio.Condition()
    current_job_id: list[str | None] = [None]  # mutable ref for use in closures
    worker_task_ref: list[asyncio.Task | None] = [None]
    # Held by the job worker and by POST /v1/ask: one answer at a time, whichever route asked.
    llm_lock = asyncio.Lock()
    agent_package_version = agent_version()

    # ---------------------------------------------------------------------------
    # Worker loop
    # ---------------------------------------------------------------------------

    async def worker_loop():
        while True:
            async with pending_cv:
                while not pending:
                    await pending_cv.wait()
                job_id = pending.popleft()
                current_job_id[0] = job_id

            job = jobs.get(job_id)
            if not job:
                current_job_id[0] = None
                continue

            job.status = "running"
            job.started_at = time.time()
            # The question's length only: its text never reaches the log (#252).
            logger.info(
                "JOB start | id=%s | queued=%.2fs | question=%d chars",
                job.id,
                job.queue_seconds or 0.0,
                len(job.question),
            )

            try:
                async with llm_lock:
                    result = await _to_thread_held(_run_query, job.question, settings, root)
                job.answer = result.get("answer", "")
                job.sources = result.get("sources", [])
                job.status = "done"
                logger.info(
                    "JOB done | id=%s | run=%.2fs | total=%.2fs",
                    job.id,
                    job.run_seconds or 0.0,
                    job.total_seconds,
                )
            except Exception as e:
                job.status = "error"
                job.error = repr(e)
                logger.exception("JOB error | id=%s | err=%s", job.id, job.error)
            finally:
                job.finished_at = time.time()
                current_job_id[0] = None

    # ---------------------------------------------------------------------------
    # Startup / shutdown
    # ---------------------------------------------------------------------------

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Load the embedding model synchronously in the main thread before the
        # worker starts, so it is never loaded inside asyncio.to_thread
        # (thread-safety).
        logger.info("Server startup: loading the embedding model...")
        _preload_models(settings)
        logger.info("Server startup: models loaded, starting the worker")
        worker_task_ref[0] = asyncio.create_task(worker_loop())

        # Log the configured research backend at startup, so the operator sees
        # right away which way it goes, without having to send an /ask call.
        try:
            from polder_agent_confluence.rag.synthesize import _resolve_backend

            backend = _resolve_backend(settings.research)
            extra = (
                f" (url={settings.research.qa_inference_url})"
                if backend == "inference_server"
                else ""
            )
            logger.info("Research backend (lazy): %s%s", backend, extra)
        except Exception as exc:  # informational only
            logger.warning("Could not resolve research backend at startup: %s", exc)
        yield
        if worker_task_ref[0] is not None:
            worker_task_ref[0].cancel()

    app = FastAPI(title=settings.pipeline.name, lifespan=lifespan)

    # ---------------------------------------------------------------------------
    # Endpoints
    # ---------------------------------------------------------------------------

    @app.post("/ask")
    async def post_ask(req: AskRequest):
        q = (req.question or "").strip()
        if not q:
            return JSONResponse({"error": "question is empty"}, status_code=400)

        job_id = str(uuid.uuid4())
        job = Job(id=job_id, question=q)
        jobs[job_id] = job

        async with pending_cv:
            pending.append(job_id)
            pos = len(pending)
            pending_cv.notify()

        return {
            "job_id": job_id,
            "status": job.status,
            "queued": True,
            "queue_size": len(pending),
            "position": pos,
            "message": "Queued. Use GET /job/{job_id} to poll status.",
        }

    @app.get("/job/{job_id}")
    async def get_job(job_id: str):
        job = jobs.get(job_id)
        if not job:
            return JSONResponse({"error": "job not found"}, status_code=404)

        pos = 0
        if job.status == "queued":
            try:
                pos = list(pending).index(job_id) + 1
            except ValueError:
                pos = 0

        return {
            "job_id": job.id,
            "status": job.status,
            "question": job.question,
            "answer": job.answer,
            "sources": job.sources,
            "error": job.error,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "queue_size": len(pending),
            "position": pos,
            "is_busy": (current_job_id[0] is not None),
            "running_job_id": current_job_id[0],
            "queue_seconds": job.queue_seconds,
            "run_seconds": job.run_seconds,
            "total_seconds": job.total_seconds,
        }

    @app.post("/search")
    async def post_search(req: SearchRequest):
        """Retrieval only, for callers that run their own synthesis (the Polder gateway).

        Deliberately bypasses the job queue: that queue exists to serialise
        the LLM, and nothing here touches it. Returns the same `sources`
        shape as a finished /ask job, so the snippet mapping stays identical.
        """
        q = (req.query or "").strip()
        if not q:
            return JSONResponse({"error": "query is empty"}, status_code=400)
        k = req.top_k if req.top_k and req.top_k > 0 else settings.research.top_k
        sources = await asyncio.to_thread(
            _run_search,
            q,
            settings,
            root,
            k,
            req.space_keys,
        )
        return {"sources": sources}

    @app.post("/v1/search")
    async def post_search_v1(req: SearchRequestV1) -> dict[str, Any]:
        # ``shards`` has the meaning ``space_keys`` has: null routes, [] searches every space.
        k = resolve_top_k(req.top_k, settings.research.top_k, SEARCH_TOP_K_MAX)
        chunks, sources = await asyncio.to_thread(
            _search_with_sources, req.query.strip(), settings, root, k, req.shards
        )
        return {"hits": to_v1_hits(chunks, sources)}

    @app.post("/v1/ask")
    async def post_ask_v1(req: AskRequestV1) -> Any:
        """Search and synthesize in the request, without the job queue (the contract is
        synchronous); the LLM lock still keeps answers one at a time."""
        k = resolve_top_k(req.top_k, settings.research.top_k, ASK_TOP_K_MAX)
        try:
            async with llm_lock:
                result, chunks = await _to_thread_held(
                    _run_ask, req.question.strip(), settings, root, k, req.shards
                )
        except Exception as exc:
            # The type only: the message may quote the prompt, which holds document text.
            logger.error("v1 ask failed | %s", type(exc).__name__)
            return JSONResponse({"detail": _INFERENCE_UNAVAILABLE}, status_code=503)
        if result.get("error"):
            # synthesize() puts the exception text into the answer; it must not reach the caller.
            return JSONResponse({"detail": _INFERENCE_UNAVAILABLE}, status_code=503)
        sources = result.get("sources") or []
        # synthesize() numbers one source per chunk; with no sources (research disabled, or no
        # hits) the answer cites nothing.
        hits = to_v1_hits(chunks, sources) if len(sources) == len(chunks) else []
        return {"answer": str(result.get("answer") or ""), "sources": hits}

    @app.get("/v1/topics")
    async def get_topics_v1() -> dict[str, Any]:
        from polder_agent_confluence.server.topics import topics

        db_path = _resolve_agent_path(root, settings.storage.database_path)
        return {"topics": await asyncio.to_thread(topics, settings, db_path)}

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        from polder_agent_confluence.rag.search import discover_shards

        return {
            "status": "ok",
            # Contract v1: the gateway compares agent and contract with the manifest.
            "agent": AGENT_ID,
            "version": agent_package_version,
            "contract": CONTRACT,
            "shards": discover_shards(settings.embeddings),
        }

    @app.get("/status")
    async def get_status():
        return {
            "is_busy": (current_job_id[0] is not None),
            "queue_size": len(pending),
            "running_job_id": current_job_id[0],
        }

    @app.get("/media/{media_id}")
    async def get_media(media_id: str, w: str | None = None):
        """Serve one harvested image by its sha256 media id (contract C3).

        ``?w=`` asks for a downscaled thumbnail; the UI paints 96 px tiles and
        has no use for a multi-megabyte original. Every reason not to
        downscale — an unlisted width, a vector or animated format, a source
        already smaller — falls back to the original instead of failing, so a
        stray query parameter can never break an <img>.
        """
        if not MEDIA_ID_RE.fullmatch(media_id):
            return JSONResponse({"error": "invalid media id"}, status_code=404)
        response = _media_response(settings, root, media_id, w)
        if response is None:
            return JSONResponse({"error": "media not found"}, status_code=404)
        return response

    @app.get("/v1/media/{media_id}")
    async def get_media_v1(media_id: str, w: str | None = None):
        """``GET /media/{media_id}`` with the contract's error: an unknown and a malformed id
        give the same 404 ``{"detail": ...}``, so probing tells a caller nothing."""
        response = _media_response(settings, root, media_id, w)
        if response is None:
            return JSONResponse({"detail": "Unknown media id"}, status_code=404)
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return HTMLResponse(ui_html)

    return app


_INFERENCE_UNAVAILABLE = "inference backend unavailable"


async def _to_thread_held[T](func: Callable[..., T], *args: Any) -> T:
    """``asyncio.to_thread`` that survives cancellation of the caller until the thread is done.

    A cancelled await would leave the worker thread generating while the caller's ``llm_lock``
    is released, so the next answer would start in parallel. Waiting here keeps the lock held
    until the thread ends; the cancellation is then re-raised.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        await asyncio.gather(fut, return_exceptions=True)
        raise


# ---------------------------------------------------------------------------
# Media serving (contract C3)
# ---------------------------------------------------------------------------


def _resolve_agent_path(project_root: Path, value: str | Path) -> Path:
    """Resolve a config path against the agent root when it is relative."""
    path = Path(value)
    return path if path.is_absolute() else project_root / path


def _media_response(
    settings: Settings, project_root: Path, media_id: str, requested_width: str | None
) -> FileResponse | None:
    """The image response for a media id; ``None`` when the id is malformed or unknown."""
    if not MEDIA_ID_RE.fullmatch(media_id):
        return None
    path = _find_media_file(settings, project_root, media_id)
    if path is None:
        return None

    media_type = _media_mime(settings, project_root, media_id, path)
    etag = media_id
    variant = _media_variant(settings, project_root, media_id, requested_width)
    if variant is not None:
        path, media_type, etag = variant

    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "ETag": etag,
            "Cache-Control": MEDIA_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
        },
    )


def _find_media_file(settings: Settings, project_root: Path, media_id: str) -> Path | None:
    """Locate the bytes for a media id via the shared MediaStore."""
    store = MediaStore(_resolve_agent_path(project_root, settings.media.dir))
    return store.find(media_id)


def _media_variant(
    settings: Settings,
    project_root: Path,
    media_id: str,
    requested_width: str | None,
) -> tuple[Path, str, str] | None:
    """Cached thumbnail for a media id as (path, content type, ETag).

    None means "serve the original", which covers every case where a variant
    is impossible or pointless. The ETag carries the width: the thumbnail is
    different bytes under the same id, so reusing the plain media id would let
    a cache answer a request for the original with a 256 px render.
    """
    width = parse_variant_width(requested_width)
    if width is None:
        return None

    store = MediaStore(_resolve_agent_path(project_root, settings.media.dir))
    path = store.ensure_variant(media_id, width, max_pixels=settings.media.max_pixels)
    if path is None:
        return None
    return path, VARIANT_MIME, f"{media_id}-w{width}"


def _media_mime(
    settings: Settings,
    project_root: Path,
    media_id: str,
    path: Path,
) -> str:
    """Content type for a media id: media-table first, extension as fallback."""
    from polder_agent_confluence.storage.database import Database

    db_path = _resolve_agent_path(project_root, settings.storage.database_path)
    if db_path.exists():
        db = Database(db_path)
        try:
            mime = db.get_media_mime(media_id)
            if mime:
                return mime
        except Exception as exc:  # serving must not depend on the database
            logger.warning("Media mime lookup failed | %s | %s", media_id, exc)
        finally:
            db.close()

    return mime_for_extension(path.suffix) or "application/octet-stream"


# ---------------------------------------------------------------------------
# Query execution (synchronous — runs in asyncio.to_thread)
# ---------------------------------------------------------------------------


def _preload_models(settings: Settings) -> None:
    """Warm up the query encoder so the first query is fast.

    With embeddings.service_url set and healthy this only probes the shared
    embedding server (no ~2.3GB local model load); otherwise it preloads the
    local sentence-transformers model as before.
    """
    try:
        from polder_agent_confluence.rag.embedder import get_query_embedder

        embedder = get_query_embedder(settings.embeddings)
        dim = embedder.dimension
        logger.info("Embedding model preloaded (dim=%d)", dim)
    except Exception as e:
        logger.warning("Embedding model preload failed: %s", e)


def _run_query(question: str, settings: Settings, project_root: Path) -> dict:
    """Search for relevant chunks and synthesize an answer (the job queue's ``/ask``)."""
    result, _chunks = _run_ask(question, settings, project_root, settings.research.top_k, None)
    return result


def _run_ask(
    question: str,
    settings: Settings,
    project_root: Path,
    k: int,
    space_keys: list[str] | None,
) -> tuple[dict, list[dict]]:
    """Search and synthesize; returns the answer payload and the chunks its sources number."""
    from polder_agent_confluence.rag.search import search
    from polder_agent_confluence.rag.synthesize import synthesize

    chunks = search(question, settings, k=k, space_keys=space_keys)

    if not chunks:
        return {
            "answer": message_catalog(settings.language).get("rag.synthesize.no_sources"),
            "sources": [],
        }, []

    result = synthesize(question, chunks, settings, project_root=project_root)
    return result, chunks


def _run_search(
    query: str,
    settings: Settings,
    project_root: Path,
    k: int,
    space_keys: list[str] | None,
) -> list[dict]:
    """Search relevant chunks and return the numbered source list, no LLM."""
    return _search_with_sources(query, settings, project_root, k, space_keys)[1]


def _search_with_sources(
    query: str,
    settings: Settings,
    project_root: Path,
    k: int,
    space_keys: list[str] | None,
) -> tuple[list[dict], list[dict]]:
    """The chunks search returned and the source list built from them, one entry per chunk."""
    from polder_agent_confluence.rag.search import search
    from polder_agent_confluence.rag.synthesize import build_sources

    chunks = search(query, settings, k=k, space_keys=space_keys)
    if not chunks:
        return [], []
    return chunks, build_sources(chunks, settings, project_root)


# ---------------------------------------------------------------------------
# Built-in HTML UI
# ---------------------------------------------------------------------------

#: Catalog keys (under ``server.ui.``) the page script receives as JSON.
_SCRIPT_KEYS = (
    "theme_dark",
    "theme_light",
    "history_placeholder",
    "sources_heading",
    "untitled",
    "source_space",
    "source_score",
    "timing_total",
    "timing_split",
    "status_line",
    "queue_running",
    "queue_position",
    "queue_waiting",
    "sending",
    "error_prefix",
    "error_unknown",
    "error_request_failed",
)

#: Catalog keys (under ``server.ui.``) placed in the markup, HTML-escaped.
_MARKUP_KEYS = (
    "html_lang",
    "subtitle",
    "theme_toggle_title",
    "theme_dark",
    "question_placeholder",
    "history_label",
    "history_placeholder",
    "history_use",
    "history_clear",
    "hint",
    "send",
    "thinking",
    "answer_heading",
)


def script_json(value: Any) -> str:
    """Serialize ``value`` as JSON that is safe inside an HTML ``<script>`` element.

    ``<``, ``>`` and ``&`` are written as ``\\u`` escapes, so no value can close the
    element (``</script>``) or open a comment; JSON.parse restores them unchanged.
    """
    text = json.dumps(value, ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_ui(settings: Settings, messages: Catalog) -> str:
    """Render the built-in HTML UI for one configuration and language.

    Every value from the configuration or the catalog is HTML-escaped before it is placed in
    the markup; the strings the page script needs travel as JSON in a non-executable
    ``<script type="application/json">`` element. The script sets all data (answers, source
    titles, snippets, history entries) through ``textContent`` and DOM nodes, never as markup.
    """
    values = {
        f"__{key.upper()}__": escape(messages.get(f"server.ui.{key}"), quote=True)
        for key in _MARKUP_KEYS
    }
    values["__TITLE__"] = escape(settings.pipeline.name, quote=True)
    values["__UI_STRINGS__"] = script_json(
        {key: messages.get(f"server.ui.{key}") for key in _SCRIPT_KEYS}
    )
    # One pass over the template: a substituted value is never scanned again, so a title
    # that happens to contain a token cannot pull other values into the wrong place.
    return _TOKEN_RE.sub(lambda m: values.get(m.group(0), m.group(0)), _ui_template())


_TOKEN_RE = re.compile(r"__[A-Z_]+__")


@functools.cache
def _ui_template() -> str:
    """The UI page template (``server/ui.html``), with ``__KEY__`` tokens for the values."""
    return resources.files(__package__).joinpath("ui.html").read_text(encoding="utf-8")
