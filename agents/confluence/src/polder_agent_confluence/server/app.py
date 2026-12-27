"""FastAPI server of the Confluence agent.

A lock guarantees the LLM is never called in parallel: questions wait for each other. The query
encoder is loaded synchronously at server startup. The HTML UI is built in, so the server runs
standalone without static files.

Endpoints (the /v1 routes are the agent contract v1: ADR 0025,
docs/contracts/agent-api.openapi.yaml):
    POST /v1/search            — retrieval only: the hits without an LLM answer
    POST /v1/ask               — search and answer in the request, one answer at a time
    GET  /v1/media/{media_id}  — a harvested image from the MediaStore (contract C3)
    GET  /v1/topics            — what the shards are about (polder_agent_confluence.server.topics)
    GET  /healthz              — liveness: agent id, version, contract, and the spaces with a shard
    GET  /                     — HTML interface (browser)

polder_agent_confluence.server.v1 has the request models and maps the hits to the v1 shapes.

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
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from html import escape
from importlib import resources
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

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

    # Held while an answer is made: one at a time, in the order the questions came in.
    llm_lock = asyncio.Lock()
    agent_package_version = agent_version()

    # ---------------------------------------------------------------------------
    # Startup / shutdown
    # ---------------------------------------------------------------------------

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Load the embedding model synchronously in the main thread before the
        # first request, so it is never loaded inside asyncio.to_thread
        # (thread-safety).
        logger.info("Server startup: loading the embedding model...")
        _preload_models(settings)
        logger.info("Server startup: models loaded")

        # Log the configured research backend at startup, so the operator sees
        # right away which way it goes, without having to ask a question.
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

    app = FastAPI(title=settings.pipeline.name, lifespan=lifespan)

    # ---------------------------------------------------------------------------
    # Endpoints
    # ---------------------------------------------------------------------------

    @app.post("/v1/search")
    async def post_search_v1(req: SearchRequestV1) -> dict[str, Any]:
        # ``shards`` are space keys: null routes by keyword, [] searches every space.
        k = resolve_top_k(req.top_k, settings.research.top_k, SEARCH_TOP_K_MAX)
        chunks, sources = await asyncio.to_thread(
            _search_with_sources, req.query.strip(), settings, root, k, req.shards
        )
        return {"hits": to_v1_hits(chunks, sources)}

    @app.post("/v1/ask")
    async def post_ask_v1(req: AskRequestV1) -> Any:
        """Search and synthesize in the request; the LLM lock keeps answers one at a time."""
        k = resolve_top_k(req.top_k, settings.research.top_k, ASK_TOP_K_MAX)
        asked = started = time.monotonic()
        try:
            async with llm_lock:
                started = time.monotonic()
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
        # The question's length only: its text never reaches the log (#252).
        logger.info(
            "v1 ask done | question=%d chars | waited=%.2fs | run=%.2fs",
            len(req.question),
            started - asked,
            time.monotonic() - started,
        )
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

    @app.get("/v1/media/{media_id}")
    async def get_media_v1(media_id: str, w: str | None = None):
        """Serve one harvested image by its sha256 media id (contract C3).

        An unknown and a malformed id give the same 404, so probing tells a caller nothing.

        ``?w=`` asks for a downscaled thumbnail; the web app paints 96 px tiles and
        has no use for a multi-megabyte original. Every reason not to
        downscale — an unlisted width, a vector or animated format, a source
        already smaller — falls back to the original instead of failing, so a
        stray query parameter can never break an <img>.
        """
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
    "sending",
    "error_prefix",
    "error_request_failed",
    "error_no_answer",
    "long_wait",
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
