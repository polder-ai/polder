"""FastAPI server for the filesystem agent (binds to loopback by default).

Endpoints:
    GET  /                    minimal HTML status page
    POST /search              synchronous FAISS search (the primary retrieval contract)
    POST /ask                 search + LLM synthesis (serialized, one at a time)
    GET  /media/{media_id}    bytes of one harvested image
    GET  /healthz             liveness + shard inventory
    GET  /status              last pipeline run, counters, potential domains, and the
                              ``index`` block: roots, the current run's progress, and
                              ``uploads_folder`` (the documents folder uploads go to, or null)
    POST /api/run             trigger a pipeline run (essential when the scheduler
                              is disabled with schedule.enabled: false)
    POST /api/rebuild-index   rebuild dirty shards in a subprocess
    /projects/...             private project documents, for the API gateway only
                              (bearer token; see polder_agent_filesystem.projects.api)
    /uploads/...              uploads into the shared documents folder, for the API gateway
                              only (the same bearer token; see polder_agent_filesystem.uploads.api)
    /ephemeral/...            incognito sessions, for the API gateway only (the same bearer
                              token; see polder_agent_filesystem.projects.ephemeral); the
                              ephemeral directory is wiped before the first request is served

The agent contract v1 (ADR 0025, docs/contracts/agent-api.openapi.yaml) is served next to the
unversioned routes above, which the gateway still calls: POST /v1/search, POST /v1/ask,
GET /v1/media/{media_id}, GET /v1/status (the ``index`` block), POST /v1/admin/run, and
POST /v1/admin/rebuild-index. Each runs the same handler logic as its unversioned twin;
polder_agent_filesystem.server.v1 maps the hits to the v1 shapes. GET /v1/topics has no twin
(polder_agent_filesystem.server.topics). GET /healthz also reports ``agent``, ``version``, and
``contract``.

The status page text comes from the message catalog of ``settings.language``; every value
interpolated into its HTML is escaped. JSON responses and error details are English API text.
"""

import asyncio
import hmac
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from polder_agent_filesystem.config import Settings, message_catalog
from polder_agent_filesystem.pipeline.progress import index_status
from polder_agent_filesystem.pipeline.scheduler import PipelineScheduler
from polder_agent_filesystem.projects.api import (
    PATH_PREFIX as PROJECTS_PATH_PREFIX,
)
from polder_agent_filesystem.projects.api import (
    UNAVAILABLE_DETAIL as PROJECTS_UNAVAILABLE,
)
from polder_agent_filesystem.projects.api import (
    ProjectsService,
    build_router,
)
from polder_agent_filesystem.projects.ephemeral import PATH_PREFIX as EPHEMERAL_PATH_PREFIX
from polder_agent_filesystem.projects.ephemeral import EphemeralService
from polder_agent_filesystem.projects.ephemeral import build_router as build_ephemeral_router
from polder_agent_filesystem.projects.jobs import JobRunner
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images
from polder_agent_filesystem.rag.synthesize import synthesize
from polder_agent_filesystem.server.topics import topics
from polder_agent_filesystem.server.v1 import (
    AGENT_ID,
    CONTRACT,
    AskRequestV1,
    SearchRequestV1,
    agent_version,
    to_v1_hits,
)
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.uploads.api import PATH_PREFIX as UPLOADS_PATH_PREFIX
from polder_agent_filesystem.uploads.api import UploadsService
from polder_agent_filesystem.uploads.api import build_router as build_uploads_router
from polder_sdk.bearer import BearerTokenMiddleware
from polder_sdk.mediastore import (
    VARIANT_MIME,
    MediaStore,
    mime_for_extension,
    parse_variant_width,
)
from polder_sdk.runfile import pid_alive

logger = logging.getLogger("filesystem.server")

# A media id is a sha256 hex digest and nothing else: this is what keeps the
# store lookup from ever becoming a path-traversal primitive.
_MEDIA_ID_RE = re.compile(r"^[a-f0-9]{64}$")

# Listed on the status page.
_ENDPOINTS = (
    "POST /search",
    "POST /ask",
    "GET /media/{media_id}",
    "GET /healthz",
    "GET /status",
    "POST /api/run",
    "POST /api/rebuild-index",
    "POST /v1/search",
    "POST /v1/ask",
    "GET /v1/media/{media_id}",
    "GET /v1/status",
    "GET /v1/topics",
    "POST /v1/admin/run",
    "POST /v1/admin/rebuild-index",
)


class SearchRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=50)
    domains: list[str] | None = None


class AskRequest(BaseModel):
    question: str
    top_k: int = Field(default=5, ge=1, le=20)
    domains: list[str] | None = None


def create_app(
    settings: Settings,
    db: Database,
    scheduler: PipelineScheduler | None = None,
    *,
    projects_token: str | None = None,
    projects_runner: JobRunner | None = None,
    ephemeral_runner: JobRunner | None = None,
) -> FastAPI:
    """Build the agent's app.

    ``projects_token`` is the per-run token of the /projects and /uploads routes (the caller
    reads it from ``POLDER_FILESYSTEM_PROJECTS_TOKEN``); None leaves them answering 503.
    ``projects_runner`` and ``ephemeral_runner`` replace the ingest subprocess of projects and
    of incognito sessions (tests). ``scheduler`` also starts the
    pipeline run an upload into the documents folder asks for.
    """
    projects = ProjectsService(settings, projects_token, runner=projects_runner)
    ephemeral = EphemeralService(settings, projects_token, runner=ephemeral_runner)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # The ephemeral wipe comes first and has no condition (ADR 0020): before any request.
        async with ephemeral.lifespan(app), projects.lifespan(app):
            yield

    app = FastAPI(title=settings.pipeline.name, lifespan=lifespan)
    app.state.projects = projects
    app.state.ephemeral = ephemeral
    # Checked before any /projects body is read; every other route keeps its own rules.
    app.add_middleware(
        BearerTokenMiddleware,
        token=projects.active_token,
        path_prefix=PROJECTS_PATH_PREFIX,
        unavailable_detail=PROJECTS_UNAVAILABLE,
    )
    # Uploads into the documents folder depend on projects (ADR 0020): the same token, the
    # same 503 while it is not set, checked before a body is read.
    app.add_middleware(
        BearerTokenMiddleware,
        token=projects.active_token,
        path_prefix=UPLOADS_PATH_PREFIX,
        unavailable_detail=PROJECTS_UNAVAILABLE,
    )
    # Incognito sessions depend on projects (ADR 0020): the same token, checked before a body.
    app.add_middleware(
        BearerTokenMiddleware,
        token=ephemeral.active_token,
        path_prefix=EPHEMERAL_PATH_PREFIX,
        unavailable_detail=PROJECTS_UNAVAILABLE,
    )
    uploads = UploadsService(settings, db, available=projects.available, scheduler=scheduler)
    app.state.uploads = uploads
    app.include_router(build_router(projects))
    app.include_router(build_uploads_router(uploads))
    app.include_router(build_ephemeral_router(ephemeral))
    ask_lock = asyncio.Lock()
    media_store = MediaStore(Path(settings.media.dir))
    messages = message_catalog(settings.language)

    def _check_api_key(request: Request) -> None:
        expected = settings.server.api_key
        if not expected:
            # Fail closed: without a configured key the admin endpoints are disabled, not open.
            raise HTTPException(
                status_code=403, detail="Admin endpoints are disabled: set server.api_key"
            )
        provided = request.headers.get("X-API-Key", "")
        if not hmac.compare_digest(provided.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    agent_package_version = agent_version()

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            # Contract v1: the gateway compares agent and contract with the manifest.
            "agent": AGENT_ID,
            "version": agent_package_version,
            "contract": CONTRACT,
            "shards": search_mod.discover_shards(settings.embeddings),
            "schedule_enabled": settings.schedule.enabled,
        }

    def index_block() -> dict[str, Any]:
        # Works for runs started by the scheduler AND by a separate pipeline process:
        # both record their progress in the shared run row (pipeline/progress.py).
        return {
            **index_status(db, settings, pid_alive),
            "uploads_folder": uploads.uploads_folder(),
        }

    @app.get("/status")
    def status() -> dict[str, Any]:
        return {
            "last_run": db.get_last_run(),
            "stats": db.get_stats(),
            "pipeline_running": scheduler.is_running if scheduler else False,
            "potential_domains": db.get_potential_domains_summary(),
            "schedule": {
                "enabled": settings.schedule.enabled,
                "cron": settings.schedule.cron,
            },
            "index": index_block(),
        }

    @app.get("/v1/status")
    def status_v1() -> dict[str, Any]:
        return {"index": index_block()}

    @app.get("/v1/topics")
    async def topics_v1() -> dict[str, Any]:
        return {"topics": await asyncio.to_thread(topics, settings, db)}

    async def search_hits(
        query: str, top_k: int, domains: list[str] | None, route: str
    ) -> search_mod.SearchOutcome:
        outcome = await asyncio.to_thread(
            search_mod.search_detailed, query, settings, top_k, domains
        )
        hits = outcome.hits
        # Corpus dedupe on the way out: logos and letterheads shared by
        # dozens of documents are house style, not an answer to anything.
        dropped = await asyncio.to_thread(
            filter_boilerplate_images, hits, db, settings.media.boilerplate_ref_threshold
        )
        if dropped:
            logger.info("Boilerplate filter dropped %d image(s) from %s", dropped, route)
        return outcome

    def with_filter(body: dict[str, Any], outcome: search_mod.SearchOutcome) -> dict[str, Any]:
        """``body`` with ``question_filter`` when the question named a period or file type."""
        if outcome.question_filter is not None:
            body["question_filter"] = outcome.question_filter
        return body

    async def ask(
        question: str, top_k: int, domains: list[str] | None
    ) -> tuple[dict[str, Any], search_mod.SearchOutcome]:
        """Search and synthesize; returns the answer payload and the search it numbers [n]."""
        async with ask_lock:  # LLM calls are serialized
            outcome = await asyncio.to_thread(
                search_mod.search_detailed, question, settings, top_k, domains
            )
            # synthesize() drops boilerplate images from ``hits`` in place, so the hits
            # returned here match the sources it built.
            result = await asyncio.to_thread(synthesize, question, outcome.hits, settings, db)
        return result, outcome

    @app.post("/search")
    async def search_endpoint(req: SearchRequest) -> dict[str, Any]:
        outcome = await search_hits(req.query, req.top_k, req.domains, "/search")
        return with_filter({"hits": outcome.hits}, outcome)

    @app.post("/v1/search")
    async def search_v1(req: SearchRequestV1) -> dict[str, Any]:
        # ``shards`` has the meaning ``domains`` has: null routes, [] searches every shard.
        outcome = await search_hits(req.query, req.top_k, req.shards, "/v1/search")
        return with_filter({"hits": to_v1_hits(outcome.hits)}, outcome)

    @app.post("/ask")
    async def ask_endpoint(req: AskRequest) -> dict[str, Any]:
        result, outcome = await ask(req.question, req.top_k, req.domains)
        return with_filter(result, outcome)

    @app.post("/v1/ask")
    async def ask_v1(req: AskRequestV1) -> dict[str, Any]:
        result, outcome = await ask(req.question, req.top_k, req.shards)
        body = {"answer": result["answer"], "sources": to_v1_hits(outcome.hits)}
        return with_filter(body, outcome)

    @app.get("/media/{media_id}")
    @app.get("/v1/media/{media_id}")
    async def media(media_id: str, w: str | None = None) -> Response:
        """Serve one harvested image by content hash.

        Content-addressed, so the bytes for an id can never change: the
        response is immutable-cacheable for a year and the ETag is the id
        itself. An unknown or malformed id is a 404: the same answer either
        way, so probing tells a caller nothing.

        ``?w=`` asks for a downscaled thumbnail. Every reason not to downscale
        (an unlisted width, a vector or animated format, a source already
        smaller) falls back to the original rather than failing, so a stray
        query parameter can never break an <img>. The ETag then carries the
        width, because the thumbnail is different bytes under the same id.
        """
        if not _MEDIA_ID_RE.fullmatch(media_id):
            raise HTTPException(status_code=404, detail="Unknown media id")
        path = await asyncio.to_thread(media_store.find, media_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Unknown media id")
        row = db.get_media(media_id)
        mime = (
            (row or {}).get("mime") or mime_for_extension(path.suffix) or "application/octet-stream"
        )
        etag = media_id

        width = parse_variant_width(w)
        if width is not None:
            # Rendering decodes the original, so it goes off the event loop.
            variant = await asyncio.to_thread(
                media_store.ensure_variant, media_id, width, max_pixels=settings.media.max_pixels
            )
            if variant is not None:
                path, mime, etag = variant, VARIANT_MIME, f"{media_id}-w{width}"

        data = await asyncio.to_thread(path.read_bytes)
        return Response(
            content=data,
            media_type=mime,
            headers={
                "ETag": etag,
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/run")
    @app.post("/v1/admin/run")
    async def run_pipeline(request: Request, retry_failed: bool = False) -> dict[str, Any]:
        _check_api_key(request)
        if scheduler is None:
            raise HTTPException(status_code=503, detail="Scheduler not initialized")
        if scheduler.is_running:
            return {"status": "already-running"}
        # ``retry_failed`` (issue #402): also parse the unchanged files whose last parse failed,
        # as ``polder-filesystem-pipeline --retry-failed`` does. The answer says how many.
        answer: dict[str, Any] = {"status": "started"}
        if retry_failed:
            answer["files_to_retry"] = await asyncio.to_thread(db.count_failed_files)
        scheduler.spawn(scheduler.run_pipeline_job(retry_failed=retry_failed))
        return answer

    @app.post("/api/rebuild-index")
    @app.post("/v1/admin/rebuild-index")
    async def rebuild_index(request: Request) -> dict[str, str]:
        _check_api_key(request)
        if scheduler is None:
            raise HTTPException(status_code=503, detail="Scheduler not initialized")
        scheduler.spawn(scheduler._rebuild_index_in_subprocess())
        return {"status": "started"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        # Everything interpolated below is escaped: domain keys can come from
        # LLM output stored in the database, shard names from file names on
        # disk, and the title from configuration.
        shards = search_mod.discover_shards(settings.embeddings)
        stats = db.get_stats()

        def text(key: str, **params: Any) -> str:
            return escape(messages.get(f"server.status_page.{key}", **params))

        rows = "".join(
            f"<tr><td>{escape(str(d['domain'] or '-'))}</td><td>{escape(str(d['files']))}</td></tr>"
            for d in stats["by_domain"]
        )
        title = escape(settings.pipeline.name)
        summary = text(
            "summary",
            shards=", ".join(shards) or messages.get("server.status_page.no_shards"),
            total=stats["total"],
            missing=stats["missing"],
            errors=stats["errors"],
        )
        endpoints = text("endpoints", endpoints=" · ".join(_ENDPOINTS))
        return f"""<!doctype html><html lang="{text("html_lang")}"><head><meta charset="utf-8">
<title>{title}</title>
<style>body{{font-family:system-ui;margin:2rem;background:#1a1b26;color:#c0caf5}}
table{{border-collapse:collapse}}td,th{{padding:.3rem .8rem;border:1px solid #3b4261}}
h1{{color:#7aa2f7}}</style></head><body>
<h1>{title}</h1>
<p>{summary}</p>
<table><tr><th>{text("column_domain")}</th><th>{text("column_files")}</th></tr>{rows}</table>
<p>{endpoints}</p>
</body></html>"""

    return app
