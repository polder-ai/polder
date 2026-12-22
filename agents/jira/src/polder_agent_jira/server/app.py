"""FastAPI server for the Jira agent (binds to loopback; see ``server.host``).

Endpoints:
    POST /ask              submit a question, get an answer with cited Jira sources
    POST /search           semantic search only, no LLM synthesis
    GET  /media/{media_id} raw bytes of a harvested attachment image
    GET  /healthz          liveness and shard inventory
    GET  /                 minimal HTML page

The agent contract v1 (ADR 0025, docs/contracts/agent-api.openapi.yaml) is served next to the
unversioned routes above, which the gateway still calls: POST /v1/search, POST /v1/ask, and
GET /v1/media/{media_id}. Each runs the same handler logic as its unversioned twin;
polder_agent_jira.server.v1 maps the hits to the v1 shapes. GET /v1/topics has no twin
(polder_agent_jira.server.topics). GET /healthz also reports ``agent``, ``version``, and
``contract``.

The synthesizer is loaded lazily on the first /ask. /search hits FAISS only and skips the
LLM entirely. Both run their blocking work (embedding, FAISS, SQLite) in a worker thread, so
one slow request never stalls the event loop for the others.

The page text comes from the message catalog of ``settings.language``. Every value the
server interpolates into the HTML is escaped, and the page script inserts search results
and answers as text nodes only (never as HTML), with links restricted to http(s).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from string import Template
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from polder_agent_jira.config import Settings, message_catalog, resolve_media_root
from polder_agent_jira.server.v1 import (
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
from polder_sdk.mediastore import (
    VARIANT_MIME,
    MediaStore,
    mime_for_extension,
    parse_variant_width,
)

logger = logging.getLogger("jira.server")

# Media ids are sha256 hex digests; anything else is rejected before it can
# reach the filesystem (fullmatch: ``$`` would let a trailing newline through).
_MEDIA_ID_RE = re.compile(r"[a-f0-9]{64}")
# One body for a malformed and an unknown id, so the answer tells nothing about the store.
_MEDIA_NOT_FOUND = {"detail": "media not found"}
_INFERENCE_UNAVAILABLE = {"detail": "inference backend unavailable"}
_MEDIA_CACHE_CONTROL = "public, max-age=31536000, immutable"

# Catalog keys (under server.ui.) the page script needs at runtime. They are
# shipped as JSON data, not spliced into the script source.
_SCRIPT_TEXT_KEYS = (
    "busy",
    "no_answer",
    "sources_heading",
    "results_heading",
    "score_label",
)


class _SynthesisFailed(Exception):
    """Synthesis raised; the cause is chained, and never reaches a response body."""


class AskRequest(BaseModel):
    question: str
    top_k: int | None = None
    project_keys: list[str] | None = None


class SearchRequest(BaseModel):
    query: str
    top_k: int | None = None
    project_keys: list[str] | None = None


_PAGE = Template("""<!doctype html>
<html lang="$html_lang">
<head>
<meta charset="utf-8">
<title>$title</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:880px;margin:2rem auto;padding:0 1rem;color:#222}
 h1{font-size:1.4rem}
 textarea{width:100%;height:5rem;font-size:1rem;padding:.5rem}
 button{padding:.5rem 1rem;font-size:1rem;cursor:pointer}
 .src{background:#f4f4f4;padding:.5rem;margin:.4rem 0;border-left:3px solid #4a6}
 .src a{text-decoration:none;color:#06c;font-weight:bold}
 .ans{white-space:pre-wrap;background:#fafafa;padding:1rem;border:1px solid #ddd;border-radius:4px}
 .small{color:#666;font-size:.85rem}
 .snippet{margin-top:.4rem}
</style>
</head><body>
<h1>$title</h1>
<p class="small">$intro</p>
<textarea id="q" placeholder="$placeholder"></textarea>
<p><button id="ask" type="button">$ask_button</button>
<button id="search" type="button">$search_button</button></p>
<div id="out"></div>
<script id="ui-text" type="application/json">$script_text</script>
<script>
// Results are rendered with DOM APIs and textContent only: an answer, a
// summary, or a chunk can never become markup, and links leave the page only
// for http(s) URLs.
const T = JSON.parse(document.getElementById('ui-text').textContent);
const out = document.getElementById('out');
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}
function safeHref(value) {
  try {
    const url = new URL(String(value || ''), window.location.href);
    return (url.protocol === 'http:' || url.protocol === 'https:') ? url.href : '';
  } catch (e) {
    return '';
  }
}
function link(url, text) {
  const href = safeHref(url);
  if (!href) return el('span', '', text);
  const a = el('a', '', text);
  a.href = href;
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  return a;
}
function score(value) { return Number(value || 0).toFixed(3); }
function show(nodes) { out.replaceChildren(...nodes); }
async function post(path, payload) {
  const r = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  return r.json();
}
function question() { return document.getElementById('q').value.trim(); }
async function ask() {
  const q = question(); if (!q) return;
  show([el('p', '', T.busy)]);
  render(await post('/ask', {question: q}));
}
async function search() {
  const q = question(); if (!q) return;
  show([el('p', '', T.busy)]);
  renderSearch(await post('/search', {query: q}));
}
function render(j) {
  const nodes = [el('div', 'ans', j.answer || T.no_answer), el('h3', '', T.sources_heading)];
  for (const s of (j.sources || [])) {
    const row = el('div', 'src');
    row.append('[' + s.n + '] ', link(s.url, s.issue_key), ' — ' + (s.summary || '') + ' ');
    row.append(el('span', 'small', '(' + (s.status || '') + ', '
      + String(s.updated || '').slice(0, 10) + ', ' + T.score_label + ' ' + score(s.score) + ')'));
    nodes.push(row);
  }
  show(nodes);
}
function renderSearch(j) {
  const nodes = [el('h3', '', T.results_heading)];
  for (const h of (j.hits || [])) {
    const row = el('div', 'src');
    row.append(link(j.deeplink_base + '/' + (h.issue_key || ''), h.issue_key),
      ' — ' + (h.summary || '') + ' ');
    row.append(el('span', 'small', '(' + (h.status || '') + ', '
      + T.score_label + ' ' + score(h.score) + ')'));
    row.append(el('div', 'small snippet', String(h.chunk || '').slice(0, 400) + '…'));
    nodes.push(row);
  }
  show(nodes);
}
document.getElementById('ask').addEventListener('click', ask);
document.getElementById('search').addEventListener('click', search);
</script>
</body></html>
""")


def _script_json(value: Any) -> str:
    """JSON for a ``<script type="application/json">`` block that cannot close the tag."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def render_page(settings: Settings, messages: Catalog) -> str:
    """The HTML page at GET /, with every interpolated value escaped."""

    def text(key: str) -> str:
        return escape(messages.get(f"server.ui.{key}"))

    return _PAGE.substitute(
        html_lang=text("html_lang"),
        title=escape(settings.pipeline.name),
        intro=text("intro"),
        placeholder=text("placeholder"),
        ask_button=text("ask_button"),
        search_button=text("search_button"),
        script_text=_script_json(
            {key: messages.get(f"server.ui.{key}") for key in _SCRIPT_TEXT_KEYS}
        ),
    )


def create_app(settings: Settings, project_root: Path | None = None) -> FastAPI:
    """Build the FastAPI app.

    Args:
        settings: the loaded configuration.
        project_root: base directory for relative paths in settings built in code
            (:func:`~polder_agent_jira.config.load_config` already anchors them).
    """
    messages = message_catalog(settings.language)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Log the research backend 'auto' resolves to, so an operator sees at
        # startup whether answers come from the shared inference server or a
        # local model. Resolution itself stays lazy: this is informational only.
        from polder_agent_jira.rag.synthesize import resolved_backend_name

        try:
            research = settings.research
            resolved = resolved_backend_name(research)
            extra = f" (url={research.qa_inference_url})" if resolved == "inference_server" else ""
            logger.info("Research backend (lazy): %s%s", resolved, extra)
        except Exception as exc:  # informational only
            logger.warning("Could not resolve research backend at startup: %s", exc)
        yield

    app = FastAPI(title=settings.pipeline.name, lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse(render_page(settings, messages))

    agent_package_version = agent_version()

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        from polder_agent_jira.rag.search import discover_shards

        shards = discover_shards(settings.embeddings)
        return {
            "status": "ok",
            # Contract v1: the gateway compares agent and contract with the manifest.
            "agent": AGENT_ID,
            "version": agent_package_version,
            "contract": CONTRACT,
            "shards": shards,
            "deeplink_base": settings.deeplink.base_url,
        }

    @app.get("/media/{media_id}")
    @app.get("/v1/media/{media_id}")
    async def get_media(media_id: str, w: str | None = None) -> Response:
        """Serve harvested image bytes.

        Content-addressed, so the id fully determines the bytes: the response is immutable
        and safe to cache forever. Unknown or malformed ids give 404, never a filesystem
        error.

        ``?w=`` asks for a downscaled thumbnail. Every reason not to downscale (an unlisted
        width, a vector or animated format, a source already smaller) falls back to the
        original rather than failing, so a stray query parameter can never break an <img>.
        The ETag carries the width: the thumbnail is different bytes under the same id.
        """
        if not _MEDIA_ID_RE.fullmatch(media_id):
            return JSONResponse(_MEDIA_NOT_FOUND, status_code=404)

        store = MediaStore(resolve_media_root(settings.media, project_root))
        path = store.find(media_id)
        if path is None:
            return JSONResponse(_MEDIA_NOT_FOUND, status_code=404)

        mime = mime_for_extension(path.suffix) or "application/octet-stream"
        etag = media_id
        width = parse_variant_width(w)
        if width is not None:
            variant = store.ensure_variant(media_id, width, max_pixels=settings.media.max_pixels)
            if variant is not None:
                path, mime, etag = variant, VARIANT_MIME, f"{media_id}-w{width}"

        response = FileResponse(path, media_type=mime)
        response.headers["etag"] = etag
        response.headers["cache-control"] = _MEDIA_CACHE_CONTROL
        response.headers["x-content-type-options"] = "nosniff"
        return response

    def _search_hits(query: str, k: int, project_keys: list[str] | None) -> list[dict[str, Any]]:
        """Blocking part of /search and /v1/search: query embedding, FAISS, SQLite ref counts."""
        from polder_agent_jira.rag import search as search_mod
        from polder_agent_jira.rag.media_filter import filter_boilerplate_images
        from polder_agent_jira.rag.synthesize import enrich_images_with_source_url

        hits = search_mod.search(
            query=query,
            settings=settings,
            k=k,
            project_keys=project_keys,
        )
        # `images` is part of the agent API contract; shards built before image
        # harvesting simply carry an empty list.
        for hit in hits:
            hit.setdefault("images", [])
        # House-style images (logo, letterhead) never leave the server.
        # Query-time filtering keeps the threshold tunable without a re-ingest:
        # the bytes and the media rows stay in place.
        filter_boilerplate_images(hits, settings, project_root)
        # Attachment deep links (source_url) are built at query time from
        # deeplink.attachment_base_url; images without an attachment_id (older
        # shards) pass through without the key.
        for hit in hits:
            hit["images"] = enrich_images_with_source_url(
                hit.get("images") or [],
                settings.deeplink.attachment_base_url,
            )
        return hits

    @app.post("/search")
    async def post_search(req: SearchRequest) -> JSONResponse:
        # Embedding the query and scanning FAISS shards block for as long as
        # they take; run them off the event loop.
        k = req.top_k or settings.research.top_k
        hits = await asyncio.to_thread(_search_hits, req.query, k, req.project_keys)
        return JSONResponse(
            {
                "hits": hits,
                "deeplink_base": settings.deeplink.base_url.rstrip("/"),
            }
        )

    @app.post("/v1/search")
    async def post_search_v1(req: SearchRequestV1) -> dict[str, Any]:
        # ``shards`` has the meaning ``project_keys`` has: null routes by keyword, [] searches
        # every project, a list restricts to those projects.
        k = resolve_top_k(req.top_k, settings.research.top_k, SEARCH_TOP_K_MAX)
        hits = await asyncio.to_thread(_search_hits, req.query, k, req.shards)
        return {"hits": to_v1_hits(hits, settings.deeplink.base_url)}

    @app.get("/v1/topics")
    async def get_topics_v1() -> dict[str, Any]:
        from polder_agent_jira.rag.media_filter import resolve_database_path
        from polder_agent_jira.server.topics import topics

        db_path = resolve_database_path(settings, project_root)
        return {"topics": await asyncio.to_thread(topics, settings, db_path)}

    async def _ask(
        question: str, k: int, project_keys: list[str] | None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Search and synthesize; returns the answer payload and the hits it numbers [n]."""
        from polder_agent_jira.rag import search as search_mod
        from polder_agent_jira.rag.synthesize import synthesize

        hits = await asyncio.to_thread(
            search_mod.search,
            question,
            settings,
            k,
            project_keys,
        )
        # synthesize() drops boilerplate images from ``hits`` in place, so the hits returned
        # here match the sources it built.
        try:
            result = await asyncio.to_thread(
                synthesize,
                question,
                hits,
                settings,
                project_root,
            )
        except Exception as exc:
            raise _SynthesisFailed from exc
        return result, hits

    @app.post("/ask")
    async def post_ask(req: AskRequest) -> JSONResponse:
        k = req.top_k or settings.research.top_k
        result, _hits = await _ask(req.question, k, req.project_keys)
        return JSONResponse(result)

    @app.post("/v1/ask", response_model=None)
    async def post_ask_v1(req: AskRequestV1) -> dict[str, Any] | JSONResponse:
        from polder_agent_jira.rag.synthesize import enrich_images_with_source_url

        k = resolve_top_k(req.top_k, settings.research.top_k, ASK_TOP_K_MAX)
        try:
            result, hits = await _ask(req.question, k, req.shards)
        except _SynthesisFailed as exc:
            # The type only: the backend's message can quote the prompt.
            cause = exc.__cause__
            logger.error("ask: synthesis failed (%s)", type(cause).__name__)
            return JSONResponse(_INFERENCE_UNAVAILABLE, status_code=503)
        if result.get("sources") and not str(result.get("answer") or "").strip():
            # The inference backend logs its failure and returns "" instead of raising.
            logger.error("ask: the backend returned no answer for %d sources", len(hits))
            return JSONResponse(_INFERENCE_UNAVAILABLE, status_code=503)
        # No sources when synthesis is off or found nothing: the answer cites none of the hits.
        hits = hits if result.get("sources") else []
        for hit in hits:
            hit["images"] = enrich_images_with_source_url(
                hit.get("images") or [], settings.deeplink.attachment_base_url
            )
        return {
            "answer": str(result.get("answer") or ""),
            "sources": to_v1_hits(hits, settings.deeplink.base_url),
        }

    return app
